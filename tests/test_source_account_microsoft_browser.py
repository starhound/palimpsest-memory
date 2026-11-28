import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from palimpsest.knowledge_accounts import AccountError, SourceAccounts
from palimpsest.knowledge_sources import KnowledgeSources
from palimpsest.store import Store


class Principal:
    agent = "alice"
    deployment = "test"
    workspace = "team"
    role = "admin"
    credential_id = "credential-alice"


class MicrosoftPrincipal:
    agent = "bob"
    deployment = "test"
    workspace = "team"
    role = "admin"
    credential_id = "credential-bob"


class GraphFixtureTransport:
    """Minimal Graph fixture used by the real OneDriveClient implementation."""

    requests_seen: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    def __call__(self, method, url, headers=None, body=None, max_bytes=8_000_000):
        self.requests_seen.append((method, url, dict(headers or {})))
        if url == "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType":
            payload = {"id": "drive-id-private", "driveType": "personal"}
            return 200, {}, json.dumps(payload).encode()
        if url.startswith("https://graph.microsoft.com/v1.0/me/drive/root/children"):
            payload = {
                "value": [
                    {
                        "id": "selected-file-id",
                        "name": "Selected.txt",
                        "file": {"mimeType": "text/plain"},
                        "size": 25,
                    },
                    {
                        "id": "unselected-file-id",
                        "name": "Unselected.txt",
                        "file": {"mimeType": "text/plain"},
                        "size": 18,
                    },
                ]
            }
            return 200, {}, json.dumps(payload).encode()
        if url.startswith(
            "https://graph.microsoft.com/v1.0/me/drive/items/selected-file-id?"
        ):
            payload = {
                "id": "selected-file-id",
                "name": "Selected.txt",
                "file": {"mimeType": "text/plain"},
                "size": 25,
                "eTag": "etag-selected-v1",
                "parentReference": {"driveId": "drive-id-private"},
                "@microsoft.graph.downloadUrl": "https://tenant.sharepoint.com/download/selected.txt?sig=fixture",
            }
            return 200, {}, json.dumps(payload).encode()
        if url == "https://tenant.sharepoint.com/download/selected.txt?sig=fixture":
            return 200, {}, b"Only the selected OneDrive document."
        raise AssertionError(f"unexpected fixture URL: {url}")


class MicrosoftBrowserSourceAccountTests(unittest.TestCase):
    def test_device_authorize_browse_attach_and_refresh_are_owner_bound_and_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            store = Store(root / "knowledge.sqlite3", namespace="test", workspace="team")
            knowledge = KnowledgeSources(store)
            fixture = GraphFixtureTransport()
            oauth_calls = []
            now = [1000]
            GraphFixtureTransport.requests_seen = []

            def oauth_transport(method, url, headers, body, max_bytes):
                from urllib.parse import parse_qs

                fields = parse_qs(body.decode())
                oauth_calls.append((method, url, fields))
                if url.endswith("/devicecode"):
                    payload = {
                        "device_code": "DEVICE-CODE-PRIVATE",
                        "user_code": "ABCD-EFGH",
                        "verification_uri": "https://microsoft.com/devicelogin",
                        "expires_in": 900,
                        "interval": 5,
                    }
                elif fields.get("grant_type") == [
                    "urn:ietf:params:oauth:grant-type:device_code"
                ]:
                    payload = {
                        "access_token": "ACCESS-TOKEN-PRIVATE",
                        "refresh_token": "REFRESH-TOKEN-PRIVATE",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "Files.Read",
                    }
                else:
                    raise AssertionError("unexpected OAuth request")
                return 200, {}, json.dumps(payload).encode()

            with tempfile.TemporaryDirectory() as data_root:
                with patch.dict(
                    os.environ,
                    {"PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": data_root},
                ):
                    accounts = SourceAccounts(store, knowledge, config)
                    accounts.microsoft_login.transport = oauth_transport
                    accounts.microsoft_login.graph_transport = fixture
                    accounts.microsoft_login.clock = lambda: now[0]
                    configured = accounts.microsoft_login.configure(
                        Principal(),
                        "12345678-abcd-4321-abcd-123456789012",
                        "consumers",
                    )
                    self.assertTrue(configured["configured"])

                    pending = accounts.dispatch(
                        "source_authorize", {"provider": "onedrive"}, Principal()
                    )
                    self.assertEqual(pending["state"], "pending")
                    self.assertEqual(pending["verification_uri"], "https://microsoft.com/devicelogin")
                    self.assertEqual(pending["user_code"], "ABCD-EFGH")
                    self.assertNotIn("DEVICE-CODE-PRIVATE", json.dumps(pending))
                    self.assertNotIn("ACCESS-TOKEN-PRIVATE", json.dumps(pending))
                    now[0] += 5
                    connected = accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": pending["authorization_id"]},
                        Principal(),
                    )
                    self.assertEqual(connected["state"], "connected")
                    account_id = connected["account_id"]
                    self.assertNotIn("ACCESS-TOKEN-PRIVATE", json.dumps(connected))
                    self.assertNotIn("REFRESH-TOKEN-PRIVATE", json.dumps(connected))

                    with patch(
                        "palimpsest.knowledge_connectors.SafeHTTP", GraphFixtureTransport
                    ):
                        listing = accounts.dispatch(
                            "source_browse",
                            {"account_id": account_id, "kind": "items"},
                            Principal(),
                        )
                        selected = next(
                            row
                            for row in listing["selections"]
                            if row["label"] == "Selected.txt"
                        )
                        self.assertTrue(listing["enumeration_complete"])
                        self.assertEqual(listing["returned_count"], 2)
                        self.assertEqual(selected["mime_type"], "text/plain")
                        self.assertEqual(selected["size_bytes"], 25)
                        attached = accounts.dispatch(
                            "source_attach",
                            {"account_id": account_id, "selection_id": selected["selection_id"]},
                            Principal(),
                        )
                        first = accounts.dispatch(
                            "source_refresh",
                            {"source_id": attached["source_id"], "expected_generation": 0},
                            Principal(),
                        )
                        second = accounts.dispatch(
                            "source_refresh",
                            {"source_id": attached["source_id"], "expected_generation": 1},
                            Principal(),
                        )

                    self.assertEqual(first["documents"], 1)
                    self.assertEqual(first["new_chunks"], 1)
                    self.assertGreaterEqual(second["reused_chunks"], 1)
                    self.assertEqual(second["new_chunks"], 0)
                    with store._connection() as db:
                        source = db.execute(
                            "SELECT acl_json,authorization_json FROM knowledge_sources WHERE id=?",
                            (attached["source_id"],),
                        ).fetchone()
                        documents = db.execute(
                            "SELECT path,title,external_id,content_hash FROM knowledge_documents WHERE source_id=? AND state='active'",
                            (attached["source_id"],),
                        ).fetchall()
                        chunk_count = db.execute(
                            "SELECT count(*) FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id JOIN knowledge_documents d ON d.id=r.document_id WHERE d.source_id=?",
                            (attached["source_id"],),
                        ).fetchone()[0]
                        memories = db.execute("SELECT count(*) FROM memories").fetchone()[0]
                    self.assertEqual(json.loads(source["acl_json"]), [{
                        "agent": "alice", "deployment": "test", "workspace": "team"
                    }])
                    self.assertEqual(json.loads(source["authorization_json"])["external_account_id"], "drive-id-private")
                    self.assertEqual(len(documents), 1)
                    self.assertEqual(documents[0]["external_id"], "selected-file-id")
                    self.assertEqual(documents[0]["title"], "Selected.txt")
                    self.assertNotIn("unselected-file-id", json.dumps(GraphFixtureTransport.requests_seen))
                    download_request = next(
                        request
                        for request in GraphFixtureTransport.requests_seen
                        if "tenant.sharepoint.com/download" in request[1]
                    )
                    self.assertNotIn("Authorization", download_request[2])
                    self.assertEqual(chunk_count, 1)
                    self.assertEqual(memories, 0)
                    self.assertNotIn("ACCESS-TOKEN-PRIVATE", json.dumps(source["authorization_json"]))

                    foreign = MicrosoftPrincipal()
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_authorization",
                            {"authorization_id": pending["authorization_id"]},
                            foreign,
                        )
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_browse", {"account_id": account_id}, foreign
                        )
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_attach",
                            {"account_id": account_id, "selection_id": selected["selection_id"]},
                            foreign,
                        )
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_refresh",
                            {"source_id": attached["source_id"], "expected_generation": 2},
                            foreign,
                        )

                    self.assertTrue(oauth_calls)
                    self.assertNotIn("ACCESS-TOKEN-PRIVATE", json.dumps(oauth_calls))
                    self.assertTrue(
                        all(
                            "ACCESS-TOKEN-PRIVATE" not in json.dumps(value)
                            for value in (pending, connected, listing, attached, first, second)
                        )
                    )


if __name__ == "__main__":
    unittest.main()
