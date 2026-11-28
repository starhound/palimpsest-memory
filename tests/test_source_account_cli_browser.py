import io
import json
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from palimpsest.knowledge_accounts import AccountError, SourceAccounts
from palimpsest.knowledge_connectors import RcloneDocumentConnector
from palimpsest.knowledge_sources import KnowledgeSources
from palimpsest.store import Store


class Principal:
    agent = "alice"
    deployment = "test"
    workspace = "team"
    role = "admin"
    credential_id = "credential-alice"


class OtherPrincipal:
    agent = "bob"
    deployment = "test"
    workspace = "team"
    role = "admin"
    credential_id = "credential-bob"


class RcloneFixture:
    CONTENT = b"Only the selected CLI document."
    calls: ClassVar[list] = []

    @classmethod
    def run(cls, _connector, args, _max_output, *, deadline=None):
        del deadline
        cls.calls.append(list(args))
        if args[0] == "lsjson":
            rows = [
                {
                    "Path": "Selected.txt",
                    "Size": len(cls.CONTENT),
                    "IsDir": False,
                    "ModTime": "2026-11-06T12:00:00Z",
                    "Hashes": {"SHA-256": "selected-revision"},
                },
                {
                    "Path": "Unselected.txt",
                    "Size": 18,
                    "IsDir": False,
                    "ModTime": "2026-11-06T12:00:00Z",
                    "Hashes": {"SHA-256": "unselected-revision"},
                },
            ]
            if "--max-depth" not in args:
                rows = rows[:1]
            return json.dumps(rows).encode()
        if args[0] == "cat":
            if args[-1] != "palimpsest:Selected.txt":
                raise AssertionError("only the explicitly selected file may be read")
            return cls.CONTENT
        raise AssertionError(f"unexpected rclone command: {args[0]}")


def _docx_fixture(text):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "word/document.xml",
            f"<w:document><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:document>",
        )
    return output.getvalue()


def _pdf_fixture(text):
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(pdf)


class RcloneDocumentFixture:
    files: ClassVar[dict[str, bytes]] = {}
    cat_paths: ClassVar[list[str]] = []

    @classmethod
    def run(cls, _connector, args, max_output, *, deadline=None):
        del deadline
        if args[0] == "lsjson":
            if "--max-depth" in args:
                rows = [
                    {"Path": "Docs", "Size": 0, "IsDir": True},
                    {"Path": "Outside.pdf", "Size": 12, "IsDir": False},
                ]
            else:
                rows = [
                    {"Path": name, "Size": -1, "IsDir": False}
                    for name in cls.files
                ]
            return json.dumps(rows).encode()
        if args[0] == "cat":
            path = args[-1]
            prefix = "palimpsest:Docs/"
            if not path.startswith(prefix):
                raise AssertionError("only the selected Docs folder may be read")
            name = path[len(prefix) :]
            cls.cat_paths.append(path)
            content = cls.files[name]
            if len(content) > max_output:
                raise AssertionError("connector did not pass the per-item output cap")
            return content
        raise AssertionError(f"unexpected rclone command: {args[0]}")


class CliBrowserAuthorizationTests(unittest.TestCase):
    def test_unconfigured_provider_without_rclone_reports_cli_method_and_install_reason(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}', encoding="utf-8")
            config.chmod(0o600)
            store = Store(root / "knowledge.sqlite3", namespace="test", workspace="team")
            with (
                patch.dict(
                    os.environ,
                    {"PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "source-data")},
                ),
                patch("shutil.which", return_value=None),
            ):
                accounts = SourceAccounts(store, KnowledgeSources(store), config)
                providers = accounts.dispatch("source_accounts", {}, Principal())[
                    "providers"
                ]
                for provider in ("google_drive", "onedrive"):
                    with self.subTest(provider=provider):
                        row = next(
                            item for item in providers if item["provider"] == provider
                        )
                        self.assertEqual(
                            row["authorization_method"], "rclone-browser-helper"
                        )
                        self.assertFalse(row["capabilities"]["can_authorize"])
                        self.assertIn("Install the rclone CLI", row["reason"])
                        with self.assertRaises(AccountError):
                            accounts.dispatch(
                                "source_authorize", {"provider": provider}, Principal()
                            )

    def test_google_and_microsoft_cli_flows_are_read_only_owner_bound_and_one_use(self):
        from palimpsest.knowledge_connectors import GoogleDriveClient, OneDriveClient

        for provider, identity_url, identity_response, expected_scopes, method in (
            (
                "google_drive",
                "https://www.googleapis.com/drive/v3/about?fields=user(permissionId,emailAddress)",
                {
                    "user": {
                        "permissionId": "google-account-id",
                        "emailAddress": "alice@example.test",
                    }
                },
                ["https://www.googleapis.com/auth/drive.readonly"],
                "google-drive-cli-oauth",
            ),
            (
                "onedrive",
                "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType",
                {"id": "microsoft-drive-id", "driveType": "personal"},
                ["Files.Read", "offline_access"],
                "onedrive-cli-oauth",
            ),
        ):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = root / "accounts.json"
                config.write_text('{"accounts":[]}', encoding="utf-8")
                config.chmod(0o600)
                store = Store(
                    root / "knowledge.sqlite3", namespace="test", workspace="team"
                )
                knowledge = KnowledgeSources(store)
                knowledge.initialize()

                def rclone_probe(executable):
                    return "/usr/bin/rclone" if executable == "rclone" else None

                with (
                    patch.dict(
                        os.environ,
                        {
                            "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(
                                root / "source-data"
                            )
                        },
                    ),
                    patch("shutil.which", side_effect=rclone_probe),
                ):
                    accounts = SourceAccounts(store, knowledge, config)
                    RcloneFixture.calls = []
                    listing = accounts.dispatch("source_accounts", {}, Principal())
                    provider_row = next(
                        row
                        for row in listing["providers"]
                        if row["provider"] == provider
                    )
                    self.assertTrue(provider_row["capabilities"]["can_authorize"])
                    self.assertEqual(
                        provider_row["authorization_method"], "rclone-browser-helper"
                    )
                    self.assertEqual(provider_row["scopes"], expected_scopes)
                    self.assertFalse(provider_row["configuration"]["configured"])

                    pending = accounts.dispatch(
                        "source_authorize", {"provider": provider}, Principal()
                    )
                    self.assertEqual(pending["state"], "client_authorize_required")
                    self.assertEqual(pending["provider"], provider)
                    self.assertEqual(
                        pending["authorization_method"], "rclone-browser-helper"
                    )
                    self.assertEqual(pending["scopes"], expected_scopes)
                    self.assertIn("rclone authorize", pending["command"])
                    self.assertNotIn("Files.Read.All", pending["command"])
                    if provider == "google_drive":
                        self.assertIn('"drive"', pending["command"])
                        self.assertIn("drive.readonly", pending["command"])
                    else:
                        self.assertIn('"onedrive"', pending["command"])
                        self.assertIn("Files.Read offline_access", pending["command"])

                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_authorization",
                            {"authorization_id": pending["authorization_id"]},
                            OtherPrincipal(),
                        )
                    narrow_scope = (
                        "drive.readonly"
                        if provider == "google_drive"
                        else "Files.Read offline_access"
                    )
                    broad_scopes = (
                        [
                            "https://www.googleapis.com/auth/drive.readonly",
                            "https://www.googleapis.com/auth/drive",
                        ]
                        if provider == "google_drive"
                        else ["Files.Read", "Files.Read.All", "offline_access"]
                    )
                    client = (
                        GoogleDriveClient
                        if provider == "google_drive"
                        else OneDriveClient
                    )
                    for claims in (
                        {"scope": narrow_scope, "scopes": broad_scopes},
                        {"scope": narrow_scope, "scopes": [narrow_scope]},
                        {"scope": None, "scopes": broad_scopes},
                        {"scope": None},
                        {"scopes": []},
                    ):
                        rejected = accounts.dispatch(
                            "source_authorize", {"provider": provider}, Principal()
                        )
                        bad_token = json.dumps(
                            {
                                "access_token": "PRIVATE-ACCESS-TOKEN",
                                "refresh_token": "PRIVATE-REFRESH-TOKEN",
                                "token_type": "Bearer",
                                "expires_in": 3600,
                                **claims,
                            }
                        )
                        with patch.object(client, "_json") as identity:
                            with self.assertRaises(AccountError):
                                accounts.complete_authorization(
                                    Principal(),
                                    rejected["authorization_id"],
                                    bad_token,
                                )
                        identity.assert_not_called()
                    pending = accounts.dispatch(
                        "source_authorize", {"provider": provider}, Principal()
                    )
                    token = json.dumps(
                        {
                            "access_token": "PRIVATE-ACCESS-TOKEN",
                            "refresh_token": "PRIVATE-REFRESH-TOKEN",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            **(
                                {"scope": "drive.readonly"}
                                if provider == "google_drive"
                                else {}
                            ),
                        }
                    )
                    with patch.object(
                        client,
                        "_json",
                        return_value=(identity_response, {}),
                    ) as identity:
                        completed = accounts.complete_authorization(
                            Principal(), pending["authorization_id"], token
                        )
                    self.assertEqual(identity.call_args.args[0], identity_url)
                    self.assertEqual(completed["state"], "connected")
                    self.assertEqual(completed["authorization_method"], method)
                    self.assertEqual(completed["scopes"], expected_scopes)
                    self.assertNotIn("PRIVATE-ACCESS-TOKEN", json.dumps(completed))
                    self.assertNotIn("PRIVATE-REFRESH-TOKEN", json.dumps(completed))
                    polled = accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": pending["authorization_id"]},
                        Principal(),
                    )
                    self.assertEqual(polled["state"], "connected")
                    self.assertEqual(polled["account_id"], completed["account_id"])
                    self.assertNotIn("PRIVATE-ACCESS-TOKEN", json.dumps(polled))
                    current_listing = accounts.dispatch("source_accounts", {}, Principal())
                    self.assertIn(completed["account_id"], [row["account_id"] for row in current_listing["accounts"]], current_listing)
                    connected_profile = next(
                        row for row in current_listing["accounts"]
                        if row["account_id"] == completed["account_id"]
                    )
                    self.assertEqual(
                        connected_profile["identity"],
                        (
                            {"state": "verified", "label": "alice@example.test"}
                            if provider == "google_drive"
                            else {"state": "unavailable", "label": None}
                        ),
                    )
                    with self.assertRaises(AccountError):
                        accounts.complete_authorization(
                            Principal(), pending["authorization_id"], token
                        )
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_authorization",
                            {"authorization_id": pending["authorization_id"]},
                            OtherPrincipal(),
                        )

                    profile = accounts._profile(
                        completed["account_id"], accounts._owner(Principal())
                    )
                    profile_path = Path(profile.config_path)
                    self.assertEqual(stat.S_IMODE(profile_path.stat().st_mode), 0o600)
                    saved = profile_path.read_text(encoding="utf-8")
                    self.assertIn("PRIVATE-ACCESS-TOKEN", saved)
                    self.assertNotIn("client_id", saved)
                    self.assertNotIn("client_secret", saved)
                    self.assertNotIn("Files.Read.All", saved)

                    with patch.object(
                        RcloneDocumentConnector,
                        "_run",
                        new=lambda connector,
                        args,
                        max_output,
                        *,
                        deadline=None: RcloneFixture.run(
                            connector, args, max_output, deadline=deadline
                        ),
                    ):
                        listing = accounts.dispatch(
                            "source_browse",
                            {"account_id": completed["account_id"], "kind": "items"},
                            Principal(),
                        )
                        selected = next(
                            row
                            for row in listing["selections"]
                            if row["label"] == "Selected.txt"
                        )
                        self.assertIn("Unselected.txt", json.dumps(listing))
                        with self.assertRaises(AccountError):
                            accounts.dispatch(
                                "source_browse",
                                {"account_id": completed["account_id"]},
                                OtherPrincipal(),
                            )
                        attached = accounts.dispatch(
                            "source_attach",
                            {
                                "account_id": completed["account_id"],
                                "selection_id": selected["selection_id"],
                            },
                            Principal(),
                        )
                        first = accounts.dispatch(
                            "source_refresh",
                            {
                                "source_id": attached["source_id"],
                                "expected_generation": 0,
                            },
                            Principal(),
                        )
                        second = accounts.dispatch(
                            "source_refresh",
                            {
                                "source_id": attached["source_id"],
                                "expected_generation": 1,
                            },
                            Principal(),
                        )
                    self.assertEqual(first["documents"], 1)
                    self.assertEqual(first["new_chunks"], 1)
                    self.assertEqual(second["new_chunks"], 0)
                    self.assertGreaterEqual(second["reused_chunks"], 1)
                    with store._connection() as db:
                        source = db.execute(
                            "SELECT acl_json,authorization_json FROM knowledge_sources WHERE id=?",
                            (attached["source_id"],),
                        ).fetchone()
                        documents = db.execute(
                            "SELECT path,title,external_id FROM knowledge_documents WHERE source_id=? AND state='active'",
                            (attached["source_id"],),
                        ).fetchall()
                        memories = db.execute(
                            "SELECT count(*) FROM memories"
                        ).fetchone()[0]
                    self.assertEqual(
                        json.loads(source["acl_json"]),
                        [{"agent": "alice", "deployment": "test", "workspace": "team"}],
                    )
                    self.assertEqual(len(documents), 1)
                    self.assertEqual(documents[0]["title"], "Selected.txt")
                    self.assertNotIn(
                        "Unselected.txt", json.dumps([dict(row) for row in documents])
                    )
                    self.assertNotIn("PRIVATE-ACCESS-TOKEN", json.dumps(dict(source)))
                    self.assertEqual(memories, 0)
                    self.assertTrue(
                        all(
                            call[-1] == "palimpsest:Selected.txt"
                            for call in RcloneFixture.calls
                            if call[0] == "cat"
                        )
                    )
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_attach",
                            {
                                "account_id": completed["account_id"],
                                "selection_id": selected["selection_id"],
                            },
                            OtherPrincipal(),
                        )
                    self.assertNotIn("PRIVATE-ACCESS-TOKEN", json.dumps(listing))
                    self.assertNotIn("PRIVATE-REFRESH-TOKEN", json.dumps(completed))

    def test_cli_profile_indexes_bounded_docx_and_pdf_with_unknown_sizes(self):
        from palimpsest.knowledge_connectors import GoogleDriveClient

        try:
            import pypdf  # noqa: F401
        except ImportError:
            self.skipTest("PDF extraction requires the optional documents extra")

        docx = _docx_fixture("DocxEscrowRetention nine days")
        pdf = _pdf_fixture("PdfRetentionWindow eleven days")
        self.assertIn(b"\x00", docx, "DOCX fixture should exercise binary bytes")
        RcloneDocumentFixture.files = {
            "Policy.docx": docx,
            "Retention.pdf": pdf,
            "Opaque.bin": b"\x00\x01unsupported binary payload",
            "Disguised.txt": b"not text\x00despite its extension",
        }
        RcloneDocumentFixture.cat_paths = []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}', encoding="utf-8")
            config.chmod(0o600)
            store = Store(
                root / "knowledge.sqlite3", namespace="test", workspace="team"
            )
            knowledge = KnowledgeSources(store)
            with (
                patch.dict(
                    os.environ,
                    {"PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "source-data")},
                ),
                patch("shutil.which", return_value="/usr/bin/rclone"),
            ):
                accounts = SourceAccounts(store, knowledge, config)
                pending = accounts.dispatch(
                    "source_authorize", {"provider": "google_drive"}, Principal()
                )
                token = json.dumps({
                    "access_token": "PRIVATE-ACCESS-TOKEN",
                    "refresh_token": "PRIVATE-REFRESH-TOKEN",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "drive.readonly",
                })
                with patch.object(
                    GoogleDriveClient,
                    "_json",
                    return_value=(
                        {
                            "user": {
                                "permissionId": "google-docs-user",
                                "emailAddress": "alice@example.test",
                            }
                        },
                        {},
                    ),
                ):
                    connected = accounts.complete_authorization(
                        Principal(), pending["authorization_id"], token
                    )

                with patch.object(
                    RcloneDocumentConnector,
                    "_run",
                    new=lambda connector, args, max_output, *, deadline=None: RcloneDocumentFixture.run(
                        connector, args, max_output, deadline=deadline
                    ),
                ):
                    listing = accounts.dispatch(
                        "source_browse",
                        {"account_id": connected["account_id"], "kind": "folders"},
                        Principal(),
                    )
                    docs_selection = next(
                        row for row in listing["selections"] if row["label"] == "Docs"
                    )
                    attached = accounts.dispatch(
                        "source_attach",
                        {
                            "account_id": connected["account_id"],
                            "selection_id": docs_selection["selection_id"],
                        },
                        Principal(),
                    )
                    refreshed = accounts.dispatch(
                        "source_refresh",
                        {"source_id": attached["source_id"], "expected_generation": 0},
                        Principal(),
                    )

                self.assertEqual(refreshed["documents"], 2)
                self.assertEqual(refreshed["skipped_items"], 2)
                self.assertFalse(refreshed["partial"])
                self.assertTrue(refreshed["replace_missing"])
                self.assertEqual(
                    set(RcloneDocumentFixture.cat_paths),
                    {
                        "palimpsest:Docs/Policy.docx",
                        "palimpsest:Docs/Retention.pdf",
                        "palimpsest:Docs/Opaque.bin",
                        "palimpsest:Docs/Disguised.txt",
                    },
                )
                with store._connection() as db:
                    rows = db.execute(
                        "SELECT path,mime FROM knowledge_documents WHERE source_id=? AND state='active' ORDER BY path",
                        (attached["source_id"],),
                    ).fetchall()
                    memory_count = db.execute("SELECT count(*) FROM memories").fetchone()[0]
                self.assertEqual(
                    [(row["path"], row["mime"]) for row in rows],
                    [
                        ("Docs/Policy.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                        ("Docs/Retention.pdf", "application/pdf"),
                    ],
                )
                self.assertEqual(memory_count, 0)
                for query, expected_path, expected_text in (
                    ("DocxEscrowRetention", "Docs/Policy.docx", "DocxEscrowRetention"),
                    ("PdfRetentionWindow", "Docs/Retention.pdf", "PdfRetentionWindow"),
                ):
                    result = knowledge.dispatch("source_search", {"query": query}, Principal())
                    self.assertEqual(result["retrieval_status"], "supported")
                    self.assertEqual(result["results"][0]["citation"]["path"], expected_path)
                    self.assertIn(expected_text, result["results"][0]["content"])
                for query in ("unsupported binary payload", "not text despite extension"):
                    result = knowledge.dispatch("source_search", {"query": query}, Principal())
                    self.assertEqual(result["retrieval_status"], "insufficient_evidence")

                # The listing is complete, so a previously indexed supported
                # document that has disappeared must be withdrawn even while
                # other known files remain excluded by binary policy.
                RcloneDocumentFixture.files.pop("Retention.pdf")
                with patch.object(
                    RcloneDocumentConnector,
                    "_run",
                    new=lambda connector,
                    args,
                    max_output,
                    *,
                    deadline=None: RcloneDocumentFixture.run(
                        connector, args, max_output, deadline=deadline
                    ),
                ):
                    second = accounts.dispatch(
                        "source_refresh",
                        {"source_id": attached["source_id"], "expected_generation": 1},
                        Principal(),
                    )
                self.assertTrue(second["replace_missing"])
                self.assertEqual(second["documents"], 1)
                self.assertEqual(
                    knowledge.dispatch(
                        "source_search", {"query": "PdfRetentionWindow"}, Principal()
                    )["retrieval_status"],
                    "insufficient_evidence",
                )
                with store._connection() as db:
                    active_paths = db.execute(
                        "SELECT path FROM knowledge_documents WHERE source_id=? AND state='active' ORDER BY path",
                        (attached["source_id"],),
                    ).fetchall()
                self.assertEqual([row["path"] for row in active_paths], ["Docs/Policy.docx"])
                self.assertNotIn("PRIVATE-ACCESS-TOKEN", json.dumps(refreshed))
                self.assertNotIn("PRIVATE-REFRESH-TOKEN", json.dumps(refreshed))

    def test_failed_completion_consumes_flow_and_expiry_is_rejected(self):
        import time

        from palimpsest.knowledge_connectors import GoogleDriveClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}', encoding="utf-8")
            config.chmod(0o600)
            store = Store(
                root / "knowledge.sqlite3", namespace="test", workspace="team"
            )
            with (
                patch.dict(
                    os.environ,
                    {"PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "source-data")},
                ),
                patch("shutil.which", return_value="/usr/bin/rclone"),
            ):
                accounts = SourceAccounts(store, KnowledgeSources(store), config)
                flow = accounts._begin_rclone_authorization("google_drive", Principal())
                with (
                    patch.object(
                        GoogleDriveClient,
                        "_json",
                        side_effect=RuntimeError("provider verification failed"),
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    accounts.complete_authorization(
                        Principal(),
                        flow["authorization_id"],
                        json.dumps(
                            {
                                "access_token": "ACCESS",
                                "refresh_token": "REFRESH",
                                "token_type": "Bearer",
                                "expires_in": 3600,
                            }
                        ),
                    )
                self.assertNotIn(
                    flow["authorization_id"], accounts._source_authorizations
                )
                expired = accounts._begin_rclone_authorization(
                    "google_drive", Principal()
                )
                accounts._source_authorizations[expired["authorization_id"]][
                    "expires_at"
                ] = time.monotonic() - 1
                with self.assertRaises(AccountError):
                    accounts.complete_authorization(
                        Principal(), expired["authorization_id"], "{}"
                    )
                self.assertNotIn(
                    expired["authorization_id"], accounts._source_authorizations
                )

    def test_repeated_begins_replace_only_same_owner_provider_flows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}', encoding="utf-8")
            config.chmod(0o600)
            store = Store(
                root / "knowledge.sqlite3", namespace="test", workspace="team"
            )
            with (
                patch.dict(
                    os.environ,
                    {"PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "source-data")},
                ),
                patch("shutil.which", return_value="/usr/bin/rclone"),
            ):
                accounts = SourceAccounts(store, KnowledgeSources(store), config)
                ids = [
                    accounts.dispatch(
                        "source_authorize", {"provider": "google_drive"}, Principal()
                    )["authorization_id"]
                    for _ in range(130)
                ]
                owner = accounts._owner(Principal())
                active_for_owner = [
                    (key, flow)
                    for key, flow in accounts._source_authorizations.items()
                    if flow["owner"] == owner and flow["provider"] == "google_drive"
                ]
                self.assertEqual(len(active_for_owner), 1)
                self.assertEqual(active_for_owner[0][0], ids[-1])
                with self.assertRaises(AccountError):
                    accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": ids[0]},
                        Principal(),
                    )
                other = accounts.dispatch(
                    "source_authorize", {"provider": "google_drive"}, OtherPrincipal()
                )
                self.assertIn(
                    other["authorization_id"], accounts._source_authorizations
                )
                self.assertEqual(
                    len(
                        [
                            flow
                            for flow in accounts._source_authorizations.values()
                            if flow["owner"] == owner
                        ]
                    ),
                    1,
                )


if __name__ == "__main__":
    unittest.main()
