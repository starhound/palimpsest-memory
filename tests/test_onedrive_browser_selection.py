from __future__ import annotations

import json
import unittest
from urllib.parse import urlparse

from palimpsest.knowledge_connectors import (
    ConnectorError,
    ConnectorLimits,
    OneDriveClient,
)


class GraphFixture:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    def __call__(self, method, url, headers, body, max_bytes):
        self.calls.append((method, url, headers, body, max_bytes))
        status, payload = self.respond(method, url, headers, body, max_bytes)
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        return status, {}, data


class OneDriveBrowserSelectionTests(unittest.TestCase):
    def test_browse_lists_root_and_folder_children_with_stable_opaque_ids(self):
        continuation = "https://graph.microsoft.com/v1.0/me/drive/root/children?page=second"

        def respond(_method, url, _headers, _body, _max_bytes):
            if "/me/drive/root/children?" in url:
                if "page=second" in url:
                    return 200, {
                        "value": [
                            {"id": "file-2", "name": "notes.md", "file": {"mimeType": "text/markdown"}}
                        ]
                    }
                return 200, {
                    "value": [
                        {"id": "folder/opaque", "name": "Docs", "folder": {"childCount": 1}},
                        {"id": "file-1", "name": "guide.txt", "file": {"mimeType": "text/plain"}},
                    ],
                    "@odata.nextLink": continuation,
                }
            if "/me/drive/items/folder%2Fopaque/children?" in url:
                return 200, {
                    "value": [
                        {"id": "nested", "name": "nested.txt", "file": {"mimeType": "text/plain"}}
                    ]
                }
            raise AssertionError(url)

        transport = GraphFixture(respond)
        client = OneDriveClient("synthetic-token", transport=transport)
        root = client.browse()
        nested = client.browse("folder/opaque", kind="files")
        self.assertEqual([(item["id"], item["kind"]) for item in root], [
            ("folder/opaque", "folder"), ("file-1", "file"), ("file-2", "file")
        ])
        self.assertEqual(nested[0]["id"], "nested")
        self.assertTrue(all("Authorization" in call[2] for call in transport.calls))
        self.assertIn("/items/folder%2Fopaque/children?", transport.calls[-1][1])

    def test_browse_rejects_external_repeated_and_incomplete_pagination(self):
        scenarios = (
            (
                "external",
                lambda _url: "https://attacker.invalid/v1.0/me/drive/root/children?page=2",
                "outside approved origin",
            ),
            (
                "repeated",
                lambda url: url,
                "invalid OneDrive page continuation",
            ),
        )
        for name, next_link, message in scenarios:
            with self.subTest(name=name):
                holder = {}

                def respond(
                    _method,
                    url,
                    _headers,
                    _body,
                    _max_bytes,
                    scenario=name,
                    get_next=next_link,
                    current_holder=holder,
                ):
                    if scenario == "repeated":
                        return 200, {
                            "value": [],
                            "@odata.nextLink": current_holder["url"],
                        }
                    return 200, {"value": [], "@odata.nextLink": get_next(url)}

                transport = GraphFixture(respond)
                client = OneDriveClient("synthetic-token", transport=transport)
                holder["url"] = (
                    "https://graph.microsoft.com/v1.0/me/drive/root/children?"
                    "%24select=id&%24top=100"
                )
                with self.assertRaisesRegex(ConnectorError, message):
                    client.browse()

        limits = ConnectorLimits(max_pages=1)
        transport = GraphFixture(
            lambda *_args: (
                200,
                {
                    "value": [],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/drive/root/children?page=2",
                },
            )
        )
        with self.assertRaisesRegex(ConnectorError, "browse page limit exceeded"):
            OneDriveClient("synthetic-token", transport=transport, limits=limits).browse()

    def test_sync_selected_walks_only_selected_folder_and_revalidates_files(self):
        downloads = {
            "https://tenant.sharepoint.com/content/selected": b"selected-file",
            "https://tenant.sharepoint.com/content/child": b"child-file",
            "https://tenant.sharepoint.com/content/nested": b"nested-file",
        }

        def file_item(item_id, name, content_url):
            return {
                "id": item_id,
                "name": name,
                "file": {"mimeType": "text/plain"},
                "size": 20,
                "eTag": f"etag-{item_id}",
                "@microsoft.graph.downloadUrl": content_url,
            }

        def respond(method, url, headers, _body, _max_bytes):
            path = urlparse(url).path
            if path.endswith("/items/selected-folder"):
                return 200, {"id": "selected-folder", "name": "Selected", "folder": {}}
            if path.endswith("/items/selected-folder/children"):
                return 200, {
                    "value": [
                        file_item("child-file", "child.txt", "https://tenant.sharepoint.com/content/child"),
                        {"id": "nested-folder", "name": "Nested", "folder": {}},
                    ]
                }
            if path.endswith("/items/nested-folder"):
                return 200, {"id": "nested-folder", "name": "Nested", "folder": {}}
            if path.endswith("/items/nested-folder/children"):
                return 200, {
                    "value": [
                        file_item("nested-file", "nested.txt", "https://tenant.sharepoint.com/content/nested")
                    ]
                }
            if path.endswith("/items/selected-file"):
                return 200, file_item(
                    "selected-file", "selected.txt", "https://tenant.sharepoint.com/content/selected"
                )
            if url in downloads:
                self.assertIsNone(headers.get("Authorization"))
                return 200, downloads[url]
            raise AssertionError(url)

        transport = GraphFixture(respond)
        client = OneDriveClient("synthetic-token", transport=transport)
        result = client.sync_selected(
            file_ids=["selected-file"], folder_ids=["selected-folder"], delta_token="legacy-cursor"
        )
        self.assertTrue(result["complete"])
        self.assertIsNone(result["delta_token"])
        self.assertEqual(
            {record["external_id"] for record in result["records"]},
            {"selected-file", "child-file", "nested-file"},
        )
        self.assertEqual(
            {record["content"] for record in result["records"]},
            {b"selected-file", b"child-file", b"nested-file"},
        )
        self.assertFalse(any("/root/delta" in call[1] for call in transport.calls))
        self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_empty_and_missing_selected_folder_are_complete_empty_snapshots(self):
        def respond(_method, url, _headers, _body, _max_bytes):
            path = urlparse(url).path
            if path.endswith("/items/empty-folder"):
                return 200, {"id": "empty-folder", "folder": {}}
            if path.endswith("/items/empty-folder/children"):
                return 200, {"value": []}
            if path.endswith("/items/deleted-folder"):
                return 404, b""
            raise AssertionError(url)

        client = OneDriveClient("synthetic-token", transport=GraphFixture(respond))
        empty = client.sync_selected(folder_ids=["empty-folder"])
        deleted = client.sync_selected(folder_ids=["deleted-folder"])
        self.assertEqual(empty, {"records": [], "delta_token": None, "complete": True})
        self.assertEqual(deleted, {"records": [], "delta_token": None, "complete": True})

    def test_selected_folder_page_limit_never_returns_a_complete_partial_snapshot(self):
        next_url = "https://graph.microsoft.com/v1.0/me/drive/items/folder/children?page=2"

        def respond(_method, url, _headers, _body, _max_bytes):
            path = urlparse(url).path
            if path.endswith("/items/folder"):
                return 200, {"id": "folder", "folder": {}}
            if path.endswith("/items/folder/children"):
                return 200, {"value": [], "@odata.nextLink": next_url}
            raise AssertionError(url)

        client = OneDriveClient(
            "synthetic-token",
            transport=GraphFixture(respond),
            limits=ConnectorLimits(max_pages=1),
        )
        with self.assertRaisesRegex(ConnectorError, "selected folder page limit exceeded"):
            client.sync_selected(folder_ids=["folder"])

    def test_sync_selected_rejects_empty_or_malformed_selection(self):
        client = OneDriveClient("synthetic-token", transport=GraphFixture(lambda *_: (404, b"")))
        with self.assertRaisesRegex(ConnectorError, "select OneDrive files or folders"):
            client.sync_selected()
        with self.assertRaisesRegex(ConnectorError, "invalid OneDrive selection"):
            client.sync_selected(file_ids="file-id")


if __name__ == "__main__":
    unittest.main()
