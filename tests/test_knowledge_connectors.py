import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from palimpsest.knowledge_connectors import (
    ConnectorError,
    ConnectorLimits,
    GitHubClient,
    GitLabClient,
    GoogleDriveClient,
    OneDriveClient,
    RcloneDocumentConnector,
    SafeHTTP,
    _NoRedirect,
)


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers, body, max_bytes):
        self.calls.append((method, url, headers, body, max_bytes))
        for key, value in self.routes.items():
            if key in url:
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
                return 200, {}, data
        raise AssertionError("unexpected URL: " + url)


class ConnectorTests(unittest.TestCase):
    def test_git_scope_metadata_binds_provider_host_default_branch_and_revision(self):
        sha = "a" * 40
        github = GitHubClient(
            "token",
            transport=FakeTransport(
                {
                    "/branches/feature%2Fdocs": {"commit": {"sha": sha}},
                    "/repos/org/demo": {
                        "full_name": "org/demo",
                        "default_branch": "main",
                        "fork": True,
                        "parent": {"full_name": "upstream/demo"},
                    },
                }
            ),
        )
        self.assertEqual(
            github.repository_scope("org", "demo", "feature/docs"),
            {
                "host": "github.com",
                "owner": "org",
                "repository": "org/demo",
                "repository_url": "https://github.com/org/demo",
                "is_fork": True,
                "upstream": "upstream/demo",
                "default_branch": "main",
                "ref": "feature/docs",
                "revision_id": sha,
            },
        )
        gitlab = GitLabClient(
            "token",
            transport=FakeTransport(
                {
                    "/repository/branches/release": {"commit": {"id": sha}},
                    "/projects/team%2Fdocs": {
                        "path_with_namespace": "team/docs",
                        "web_url": "https://gitlab.com/team/docs",
                        "default_branch": "trunk",
                        "forked_from_project": {"path_with_namespace": "upstream/docs"},
                    },
                }
            ),
        )
        result = gitlab.repository_scope("team/docs", "release")
        self.assertEqual(result["host"], "gitlab.com")
        self.assertEqual(result["repository_url"], "https://gitlab.com/team/docs")
        self.assertEqual(result["upstream"], "upstream/docs")
        self.assertEqual(result["default_branch"], "trunk")
        self.assertEqual(result["revision_id"], sha)

    def test_gitlab_project_and_branch_browse_uses_bounded_gets(self):
        transport = FakeTransport(
            {
                "/projects?": [{"id": 12, "path_with_namespace": "team/docs", "web_url": "https://gitlab.com/team/docs", "default_branch": "main"}],
                "/repository/branches?": [{"name": "main", "default": True, "commit": {"id": "a" * 40}}],
            }
        )
        client = GitLabClient("token", transport=transport)
        projects = client.projects()
        self.assertEqual(projects, [{"id": "12", "name": "team/docs", "web_url": "https://gitlab.com/team/docs", "default_branch": "main", "is_fork": None, "upstream": None}])
        self.assertEqual(client.branches("12"), [{"name": "main", "is_default": True, "revision_id": "a" * 40}])
        self.assertEqual([call[0] for call in transport.calls], ["GET", "GET"])
        self.assertTrue(
            all("gitlab.com/api/v4/" in call[1] for call in transport.calls)
        )

    def test_gitlab_offset_pages_reject_jumps_repeats_and_malformed_cursors(self):
        class PagedTransport:
            def __init__(self, mode, cursor):
                self.mode = mode
                self.cursor = cursor
                self.page_urls = []

            def __call__(self, method, url, headers, body, max_bytes):
                if self.mode == "projects" and "/projects?" in url:
                    self.page_urls.append(url)
                    return (
                        200,
                        {"X-Next-Page": self.cursor},
                        b'[{"id":12,"path_with_namespace":"team/docs"}]',
                    )
                if self.mode == "branches" and "/repository/branches?" in url:
                    self.page_urls.append(url)
                    return 200, {"X-Next-Page": self.cursor}, b'[{"name":"main"}]'
                if self.mode == "tree":
                    if url.endswith("/api/v4/projects/acme%2Fdemo"):
                        return (
                            200,
                            {},
                            b'{"path_with_namespace":"acme/demo","web_url":"https://gitlab.com/acme/demo"}',
                        )
                    if "/repository/commits/main" in url:
                        return 200, {}, b'{"id":"cccccccccccccccccccccccccccccccccccccccc"}'
                    if "/repository/tree?" in url:
                        self.page_urls.append(url)
                        # A skipped directory on page one followed by a valid
                        # empty page would look complete if page three were
                        # accepted and page two silently omitted.
                        return (
                            200,
                            {"X-Next-Page": self.cursor},
                            b'[{"type":"tree","path":"src"}]',
                        )
                raise AssertionError("unexpected GitLab request: " + url)

        for mode in ("projects", "branches", "tree"):
            for cursor in ("3", "1", "not-a-page", "²"):
                with self.subTest(mode=mode, cursor=cursor):
                    transport = PagedTransport(mode, cursor)
                    client = GitLabClient("token", transport=transport)
                    with self.assertRaisesRegex(ConnectorError, "invalid GitLab page cursor"):
                        if mode == "projects":
                            client.projects()
                        elif mode == "branches":
                            client.branches("acme/demo")
                        else:
                            client.repository("acme/demo", ref="main")
                    self.assertEqual(len(transport.page_urls), 1)

    def test_google_drive_browse_returns_only_bounded_direct_metadata(self):
        from urllib.parse import parse_qs, urlsplit

        from palimpsest.knowledge_connectors import ConnectorLimits

        transport = FakeTransport(
            {
                "pageToken=next": {
                    "files": [
                        {
                            "id": "file-id",
                            "name": "brief.txt",
                            "mimeType": "text/plain",
                        }
                    ]
                },
                "/drive/v3/files?": {
                    "files": [
                        {
                            "id": "folder-id",
                            "name": "Docs",
                            "mimeType": "application/vnd.google-apps.folder",
                        }
                    ],
                    "nextPageToken": "next",
                },
            }
        )
        client = GoogleDriveClient(
            "access-token",
            transport=transport,
            limits=ConnectorLimits(max_pages=2, page_size=1),
        )
        items = client.browse(kind="items")
        self.assertEqual([item["kind"] for item in items], ["folder", "file"])
        self.assertEqual([item["name"] for item in items], ["Docs", "brief.txt"])
        self.assertNotIn("content", json.dumps(items))
        self.assertTrue(all(call[0] == "GET" for call in transport.calls))
        self.assertTrue(all("/drive/v3/files?" in call[1] for call in transport.calls))
        fields = parse_qs(urlsplit(transport.calls[0][1]).query)["fields"][0]
        self.assertNotIn("permissions", fields)
        self.assertNotIn("owners", fields)

    def test_google_drive_browse_refuses_page_overrun(self):
        from palimpsest.knowledge_connectors import ConnectorLimits

        transport = FakeTransport(
            {"/drive/v3/files?": {"files": [], "nextPageToken": "next"}}
        )
        client = GoogleDriveClient(
            "access-token",
            transport=transport,
            limits=ConnectorLimits(max_pages=1),
        )
        with self.assertRaises(ConnectorError):
            client.browse()

    def assert_provider_delta_ingests_and_withdraws(self, provider, records, grants):
        from palimpsest.knowledge_sources import KnowledgeSources
        from palimpsest.security import Principal
        from palimpsest.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(
                Path(tmp) / "knowledge.db", namespace="provider-test", workspace="team"
            )
            knowledge = KnowledgeSources(store)
            knowledge.initialize()
            principal = Principal(
                "principal", "alice", "dev", "team", "admin", "credential"
            )
            source = knowledge.register_attached_source(
                receipt={
                    "provider": provider,
                    "principal": grants,
                    "external_account_id": "account",
                    "credential_ref": "credential-ref",
                    "authorized_at": "2026-11-04T00:00:00Z",
                    "method": "test-consent",
                },
                label="Provider repository",
                principal=principal,
            )
            old_items = [
                {
                    "external_id": external_id,
                    "path": path,
                    "title": path,
                    "mime_type": "text/plain",
                    "revision": "a" * 40,
                    "content": f"old indexed text for {path}",
                    "acl": [grants],
                }
                for external_id, path in sorted(
                    {(item["external_id"], item["path"]) for item in records}
                )
            ]
            knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source["source_id"],
                    "expected_generation": 0,
                    "items": old_items,
                },
                principal,
            )
            result = knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source["source_id"],
                    "expected_generation": 1,
                    "items": records,
                },
                principal,
            )
            self.assertEqual(result["withdrawn_documents"], 3)
            self.assertEqual(result["embedding_calls"], 0)
            inspected = knowledge.dispatch(
                "source_inspect", {"source_id": source["source_id"]}, principal
            )
            self.assertEqual(
                {item["external_id"] for item in inspected["documents"]}, {"doc-client"}
            )

    def test_http_error_responses_are_closed_for_transient_and_terminal_statuses(self):
        for status in (429, 500, 401):
            with self.subTest(status=status):
                body = io.BytesIO(b"provider detail")
                error = HTTPError(
                    "https://api.example.test/resource",
                    status,
                    "failure",
                    {"X-RateLimit-Remaining": "0"},
                    body,
                )

                class FailingOpener:
                    def __init__(self, error):
                        self.error = error

                    def open(self, request, timeout):
                        raise self.error

                client = SafeHTTP(["api.example.test"])
                client.opener = FailingOpener(error)
                if status in (429, 500):
                    result = client("GET", "https://api.example.test/resource")
                    self.assertEqual(result[0], status)
                else:
                    with self.assertRaises(ConnectorError):
                        client("GET", "https://api.example.test/resource")
                self.assertTrue(body.closed)

    def test_redirect_handler_refuses_redirect_without_raising(self):
        request = Request("https://api.example.test/resource")
        self.assertIsNone(
            _NoRedirect().redirect_request(
                request, io.BytesIO(), 302, "Found", {}, "https://other.example.test/"
            )
        )

    def test_drive_exports_selected_workspace_docs_and_normalizes_acl(self):
        f = FakeTransport(
            {
                "/files/f1?": {
                    "id": "f1",
                    "name": "Plan",
                    "mimeType": "application/vnd.google-apps.document",
                    "version": "7",
                    "capabilities": {"canDownload": True},
                    "permissions": [
                        {
                            "type": "user",
                            "emailAddress": "a@example.test",
                            "role": "reader",
                        }
                    ],
                },
                "/export?": b"A title\n",
            }
        )
        out = GoogleDriveClient("secret", transport=f).sync(file_ids=["f1"])
        self.assertEqual(out[0]["content"], b"A title\n")
        self.assertEqual(out[0]["revision"], "7")
        self.assertEqual(
            out[0]["acl"], [{"agent": "google_drive", "deployment": "google_drive"}]
        )
        self.assertNotIn("secret", repr(out))

    def test_onedrive_follows_delta_and_never_sends_bearer_to_content_host(self):
        content_url = "https://tenant.sharepoint.com/download?opaque=1"
        f = FakeTransport(
            {
                "/delta": {
                    "value": [
                        {
                            "id": "f1",
                            "name": "Doc",
                            "eTag": "e1",
                            "file": {"mimeType": "text/plain"},
                            "@microsoft.graph.downloadUrl": content_url,
                            "parentReference": {"driveId": "d"},
                        }
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/drive/root/delta?token=z",
                },
                "sharepoint.com/download": b"hello",
            }
        )
        out = OneDriveClient("graph-secret", transport=f).sync(selected_ids=["f1"])
        self.assertEqual(
            out["delta_token"].split("?")[0],
            "https://graph.microsoft.com/v1.0/me/drive/root/delta",
        )
        self.assertEqual(out["records"][0]["content"], b"hello")
        self.assertNotIn("Authorization", f.calls[-1][2])

    def test_onedrive_rejects_arbitrary_download_host(self):
        f = FakeTransport(
            {
                "/delta": {
                    "value": [
                        {
                            "id": "f1",
                            "@microsoft.graph.downloadUrl": "https://evil.invalid/x",
                            "file": {},
                        }
                    ]
                }
            }
        )
        with self.assertRaisesRegex(ConnectorError, "outside approved"):
            OneDriveClient("token", transport=f).sync(selected_ids=["f1"])

    def test_github_pins_tree_and_reads_blob_at_immutable_commit(self):
        oid = "a" * 40
        payload = b"def f(): pass\n"
        f = FakeTransport(
            {
                "/repos/acme/demo/commits/main": {
                    "sha": "b" * 40,
                    "commit": {"committer": {"date": "2026-01-01"}},
                },
                "/git/trees/": {
                    "truncated": False,
                    "tree": [
                        {
                            "type": "blob",
                            "path": "src/a.py",
                            "sha": oid,
                            "size": len(payload),
                        }
                    ],
                },
                "/git/blobs/": {
                    "content": base64.b64encode(payload).decode(),
                    "encoding": "base64",
                },
                "/repos/acme/demo": {"full_name": "acme/demo"},
            }
        )
        result = GitHubClient("token", transport=f).repository(
            "acme", "demo", ref="main"
        )
        self.assertEqual(result["target_commit"], "b" * 40)
        self.assertEqual(result["files"][0]["content"], payload)
        self.assertEqual(result["files"][0]["revision"], "b" * 40)

    def test_github_incremental_commit_diff_keeps_rename_identity_and_tombstones(self):
        oid = "a" * 40
        body = b"renamed content\n"
        f = FakeTransport(
            {
                "/commits/main": {
                    "sha": "b" * 40,
                    "commit": {"committer": {"date": "2026-01-01"}},
                },
                "/compare/": {
                    "files": [
                        {
                            "filename": "new.txt",
                            "previous_filename": "old.txt",
                            "status": "renamed",
                            "sha": oid,
                            "size": len(body),
                        },
                        {"filename": "gone.txt", "status": "removed"},
                    ]
                },
                "/git/blobs/": {
                    "content": base64.b64encode(body).decode(),
                    "encoding": "base64",
                },
                "/repos/acme/demo": {"full_name": "acme/demo"},
            }
        )
        result = GitHubClient("token", transport=f).repository(
            "acme",
            "demo",
            ref="main",
            indexed_commit="c" * 40,
            path_identities={"old.txt": "stable-id"},
        )
        renamed = next(row for row in result["files"] if row["path"] == "new.txt")
        deleted = next(row for row in result["files"] if row["path"] == "gone.txt")
        self.assertEqual(renamed["external_id"], "stable-id")
        self.assertTrue(deleted["deleted"])
        self.assertFalse(result["complete"])

    def test_github_excluded_binary_and_oversized_deltas_withdraw_old_docs(self):
        text = b"export const name = 'cedar';\n"
        binary = b"\x89PNG\r\n\x1a\n\xff"
        routes = {
            "/compare/" + "a" * 40 + "...": {
                "files": [
                    {
                        "filename": "src/app.py",
                        "status": "modified",
                        "size": len(binary),
                        "sha": "binary",
                    },
                    {
                        "filename": "assets/large.bin",
                        "status": "modified",
                        "size": 100,
                        "sha": "large",
                    },
                    {
                        "filename": ".env",
                        "previous_filename": "README.md",
                        "status": "renamed",
                        "size": 0,
                        "sha": "unfetched",
                    },
                    {
                        "filename": "src/client.ts",
                        "status": "modified",
                        "size": len(text),
                        "sha": "text",
                    },
                ]
            },
            "/commits/main": {
                "sha": "b" * 40,
                "commit": {"committer": {"date": "2026-11-04"}},
            },
            "/git/blobs/binary": {
                "content": base64.b64encode(binary).decode(),
                "encoding": "base64",
            },
            "/git/blobs/text": {
                "content": base64.b64encode(text).decode(),
                "encoding": "base64",
            },
            "/git/blobs/large": {
                "content": base64.b64encode(b"large").decode(),
                "encoding": "base64",
            },
            "/repos/acme/demo": {"full_name": "acme/demo"},
        }
        transport = FakeTransport(routes)
        from palimpsest.knowledge_connectors import ConnectorLimits

        grant = {"agent": "alice", "deployment": "dev", "workspace": "team"}
        result = GitHubClient(
            "token",
            transport=transport,
            principal=grant,
            limits=ConnectorLimits(max_item_bytes=32),
        ).repository(
            "acme",
            "demo",
            ref="main",
            indexed_commit="a" * 40,
            path_identities={
                "src/app.py": "doc-app",
                "assets/large.bin": "doc-large",
                "README.md": "doc-readme",
                "src/client.ts": "doc-client",
            },
        )
        rows = {item["external_id"]: item for item in result["files"]}
        self.assertEqual(result["target_commit"], "b" * 40)
        self.assertEqual(rows["doc-client"]["mime_type"], "text/plain")
        self.assertFalse(rows["doc-client"]["deleted"])
        for ident in ("doc-app", "doc-large", "doc-readme"):
            self.assertTrue(rows[ident]["deleted"])
        self.assertEqual(result["skipped_items"], 3)
        self.assertEqual(result["withdrawn_skipped_items"], 3)
        self.assertEqual(
            result["skipped_item_details"],
            [
                {
                    "path": "src/app.py",
                    "stage": "eligibility",
                    "reason_code": "binary-or-invalid-utf8",
                },
                {
                    "path": "assets/large.bin",
                    "stage": "eligibility",
                    "reason_code": "oversize-or-unknown-size",
                },
                {
                    "path": None,
                    "stage": "eligibility",
                    "reason_code": "excluded-path",
                },
            ],
        )
        self.assertFalse(result["skipped_item_details_truncated"])
        self.assertFalse(any("/git/blobs/large" in call[1] for call in transport.calls))
        self.assertFalse(
            any("/git/blobs/unfetched" in call[1] for call in transport.calls)
        )
        self.assert_provider_delta_ingests_and_withdraws(
            "github", result["files"], grant
        )

    def test_refresh_skip_details_are_bounded_and_mark_truncation(self):
        from palimpsest.knowledge_connectors import ConnectorLimits

        entries = [
            {
                "filename": f"assets/large-{index}.pdf",
                "status": "modified",
                "size": 100,
                "sha": f"blob-{index}",
            }
            for index in range(55)
        ]
        transport = FakeTransport(
            {
                "/compare/": {"files": entries},
                "/commits/main": {"sha": "b" * 40},
                "/repos/acme/demo": {"full_name": "acme/demo"},
            }
        )
        result = GitHubClient(
            "token", transport=transport, limits=ConnectorLimits(max_item_bytes=32)
        ).repository("acme", "demo", ref="main", indexed_commit="a" * 40)
        self.assertEqual(result["skipped_items"], 55)
        self.assertEqual(len(result["skipped_item_details"]), 50)
        self.assertTrue(result["skipped_item_details_truncated"])
        self.assertTrue(
            all(item["reason_code"] == "oversize-or-unknown-size" for item in result["skipped_item_details"])
        )

    def test_gitlab_head_size_gates_content_and_delta_skips_withdraw_old_docs(self):
        from palimpsest.knowledge_connectors import ConnectorLimits, GitLabClient

        class GitLabTransport:
            def __init__(self):
                self.calls = []

            def __call__(self, method, url, headers, body, max_bytes):
                self.calls.append((method, url, headers, body, max_bytes))
                if url.endswith("/api/v4/projects/acme%2Fdemo"):
                    value = {
                        "path_with_namespace": "acme/demo",
                        "web_url": "https://gitlab.com/acme/demo",
                    }
                elif "/repository/commits/main" in url:
                    value = {"id": "c" * 40, "committed_date": "2026-11-04"}
                elif "/repository/compare?" in url:
                    value = {
                        "compare_timeout": False,
                        "diffs": [
                            {
                                "new_path": "src/client.ts",
                                "old_path": "src/client.ts",
                                "modified_file": True,
                            },
                            {
                                "new_path": "assets/chart.png",
                                "old_path": "assets/chart.png",
                                "modified_file": True,
                            },
                            {
                                "new_path": "assets/large.bin",
                                "old_path": "assets/large.bin",
                                "modified_file": True,
                            },
                            {
                                "new_path": ".env",
                                "old_path": "README.md",
                                "renamed_file": True,
                            },
                        ]
                    }
                elif method == "HEAD":
                    size = 100 if "large.bin" in url else 16
                    return 200, {"X-Gitlab-Size": str(size)}, b""
                elif "client.ts" in url:
                    value = {
                        "size": 16,
                        "content": base64.b64encode(b"export const x = 1;\n").decode(),
                    }
                else:
                    value = {
                        "size": 16,
                        "content": base64.b64encode(b"\x89PNG\xff\r\n").decode(),
                    }
                return 200, {}, json.dumps(value).encode()

        transport = GitLabTransport()
        grant = {"agent": "alice", "deployment": "dev", "workspace": "team"}
        result = GitLabClient(
            "token",
            transport=transport,
            principal=grant,
            limits=ConnectorLimits(max_item_bytes=32),
        ).repository(
            "acme/demo",
            ref="main",
            indexed_commit="a" * 40,
            path_identities={
                "src/client.ts": "doc-client",
                "assets/chart.png": "doc-chart",
                "assets/large.bin": "doc-large",
                "README.md": "doc-readme",
            },
        )
        rows = {item["external_id"]: item for item in result["files"]}
        self.assertEqual(result["target_commit"], "c" * 40)
        self.assertEqual(result["revision"], "c" * 40)
        self.assertEqual(rows["doc-client"]["mime_type"], "text/plain")
        self.assertFalse(rows["doc-client"]["deleted"])
        for ident in ("doc-chart", "doc-large", "doc-readme"):
            self.assertTrue(rows[ident]["deleted"])
        self.assertEqual(result["skipped_items"], 3)
        self.assertEqual(result["withdrawn_skipped_items"], 3)
        self.assertEqual(len(result["skipped_item_details"]), 3)
        self.assertTrue(
            all(item["stage"] == "eligibility" for item in result["skipped_item_details"])
        )
        self.assertTrue(
            all("content" not in item and "message" not in item for item in result["skipped_item_details"])
        )
        self.assertFalse(result["skipped_item_details_truncated"])
        self.assertFalse(
            any(call[0] == "GET" and "large.bin" in call[1] for call in transport.calls)
        )
        self.assert_provider_delta_ingests_and_withdraws(
            "gitlab", result["files"], grant
        )

    def test_gitlab_incomplete_compare_does_not_return_advancable_revision(self):
        routes = {
                "/repository/commits/main": {"id": "c" * 40},
                "/api/v4/projects/acme%2Fdemo": {
                    "path_with_namespace": "acme/demo",
                    "web_url": "https://gitlab.com/acme/demo",
                },
            }
        cases = [[], {"diffs": []}, {"compare_timeout": False}]
        cases.extend({"compare_timeout": value, "diffs": []} for value in (True, None, 0, "false", "true"))
        for comparison in cases:
            with self.subTest(comparison=comparison):
                transport = FakeTransport({"/repository/compare?": comparison, **routes})
                with self.assertRaisesRegex(ConnectorError, "GitLab"):
                    GitLabClient("token", transport=transport).repository(
                        "acme/demo", ref="main", indexed_commit="a" * 40
                    )
        transport = FakeTransport({
            "/repository/compare?": {"compare_timeout": False, "diffs": []},
            **routes,
        })
        result = GitLabClient("token", transport=transport).repository(
            "acme/demo", ref="main", indexed_commit="a" * 40,
        )
        self.assertEqual(result['target_commit'], 'c' * 40)
        self.assertEqual(result['files'], [])

    def test_server_client_rejects_empty_or_newline_token(self):
        with self.assertRaises(ConnectorError):
            GitHubClient("token\nsecret", transport=FakeTransport({}))

    def test_rclone_reads_only_explicit_profile_and_returns_owner_scoped_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            config = tmp / "authorized.conf"
            config.write_text("[fixture]\ntype = drive\n")
            config.chmod(0o600)
            executable = tmp / "rclone"
            executable.write_text(
                "#!/usr/bin/env python3\nimport json,sys\nargs=sys.argv[1:]\nif args[0]=='lsjson': print(json.dumps([{'Path':'a.txt','Size':5,'ModTime':'2026-01-01T00:00:00Z','Hashes':{'SHA-256':'abc'},'IsDir':False}]))\nelse: sys.stdout.buffer.write(b'hello')\n"
            )
            executable.chmod(0o755)
            connector = RcloneDocumentConnector(
                config,
                "fixture",
                principal={"agent": "alice", "deployment": "prod"},
                executable=str(executable),
            )
            out = connector.sync("docs")
            self.assertEqual(out["records"][0]["content"], b"hello")
            self.assertEqual(
                out["records"][0]["acl"], [{"agent": "alice", "deployment": "prod"}]
            )
            self.assertEqual(out["records"][0]["external_id"], "docs/a.txt")

    def test_rclone_unknown_export_size_remains_bounded_by_actual_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "authorized.conf"
            config.write_text("[fixture]\ntype = drive\n")
            config.chmod(0o600)
            executable = root / "rclone"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import json,sys\n"
                "if sys.argv[1] == 'lsjson':\n"
                " print(json.dumps([{'Path':'export.docx','Size':-1,'IsDir':False}]))\n"
                "else:\n"
                " sys.stdout.buffer.write(b'PK\\x03\\x04' + b'x' * 128)\n"
            )
            executable.chmod(0o755)
            connector = RcloneDocumentConnector(
                config,
                "fixture",
                principal={"workspace": "team"},
                executable=str(executable),
                limits=ConnectorLimits(max_bytes=4096, max_item_bytes=32),
            )
            with self.assertRaisesRegex(ConnectorError, "response byte limit"):
                connector.sync("Docs")

    def test_rclone_profile_is_explicit_and_commands_are_read_only(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "profile.conf"
            config.write_text("[fixture]\ntype = onedrive\n")
            config.chmod(0o600)
            log = root / "commands.log"
            executable = root / "rclone"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "assert os.environ['RCLONE_CONFIG'] == os.environ['EXPECTED_PROFILE']\n"
                "assert 'RCLONE_ONEDRIVE_TOKEN' not in os.environ\n"
                "with open(os.environ['COMMAND_LOG'], 'a') as out: out.write(sys.argv[1] + '\\n')\n"
                "if sys.argv[1] == 'lsjson': print(json.dumps([{'Path':'report.txt','Size':4,'ModTime':'2026-01-01T00:00:00Z','Hashes':{},'IsDir':False}]))\n"
                "elif sys.argv[1] == 'cat': sys.stdout.buffer.write(b'text')\n"
                "else: raise SystemExit(3)\n"
            )
            executable.chmod(0o755)
            connector = RcloneDocumentConnector(
                config,
                "fixture",
                principal={"workspace": "ws"},
                executable=str(executable),
            )
            with patch.dict(
                os.environ,
                {
                    "RCLONE_CONFIG": str(root / "ambient.conf"),
                    "RCLONE_ONEDRIVE_TOKEN": "ambient-secret",
                    "PALIMPSEST_RCLONE_EXECUTABLE": str(root / "operator-rclone"),
                    "EXPECTED_PROFILE": str(config),
                    "COMMAND_LOG": str(log),
                },
            ):
                configured = RcloneDocumentConnector(
                    config, "fixture", principal={"workspace": "ws"}
                )
                injected = RcloneDocumentConnector(
                    config,
                    "fixture",
                    principal={"workspace": "ws"},
                    executable=str(executable),
                )
                self.assertEqual(configured.executable, str(root / "operator-rclone"))
                self.assertEqual(injected.executable, str(executable))
                result = connector.sync("docs")
            self.assertEqual(result["records"][0]["content"], b"text")
            self.assertEqual(log.read_text().splitlines(), ["lsjson", "cat"])


class GitHubDeviceAuthorizationTests(unittest.TestCase):
    def test_explicit_owner_bound_device_login_returns_only_code_and_stores_token_privately(
        self,
    ):
        import os
        import tempfile
        from types import SimpleNamespace

        from palimpsest.knowledge_accounts import GitHubDeviceLogin

        class Process:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                self.status = None
                read_fd, write_fd = os.pipe()
                os.write(
                    write_fd,
                    b"Open https://github.com/login/device and enter code ABCD-1234\n",
                )
                os.close(write_fd)
                self.stdout = os.fdopen(read_fd, "rb")
                self.pid = 99999999

            def poll(self):
                return self.status

            def wait(self):
                return 0

        class Principal:
            agent = "alice"
            deployment = "prod"
            workspace = "ws"

        observed = {}

        def store(principal, token, metadata):
            observed.update(token=token, metadata=metadata)
            return "vault:opaque"

        def run(*args, **kwargs):
            return SimpleNamespace(stdout=b"ghp-secret-token")

        with tempfile.TemporaryDirectory() as root:
            auth = GitHubDeviceLogin(
                root,
                vault_store=store,
                on_connected=lambda *a: observed.update(callback=a),
                popen_factory=Process,
                run_factory=run,
            )
            pending = auth.begin(Principal())
            self.assertEqual(pending["state"], "pending")
            self.assertGreater(pending["authorization_expires_in_ms"], 0)
            self.assertLessEqual(pending["authorization_expires_in_ms"], 600_000)
            self.assertEqual(pending["scopes"], ["repo"])
            self.assertIn("write access", pending["scope_warning"])
            self.assertEqual(
                pending["verification_uri"], "https://github.com/login/device"
            )
            self.assertEqual(pending["user_code"], "ABCD-1234")
            from palimpsest.knowledge_accounts import KnowledgeAccounts

            owner_key = KnowledgeAccounts.owner_key(Principal())
            env = auth.jobs[owner_key]["env"]
            self.assertTrue(env["GH_CONFIG_DIR"].startswith(root))
            self.assertNotIn("GH_TOKEN", env)
            self.assertEqual(env["GH_BROWSER"], "/bin/true")
            auth.jobs[owner_key]["process"].status = 0
            connected = auth.poll(Principal(), pending["authorization_id"])
            self.assertEqual(connected["state"], "connected")
            self.assertEqual(connected["authorization_id"], pending["authorization_id"])
            self.assertNotIn("credential_ref", connected)
            self.assertNotIn("token", connected)
            self.assertEqual(observed["token"], "ghp-secret-token")
            self.assertEqual(observed["callback"][1], "vault:opaque")
            self.assertFalse(Path(env["GH_CONFIG_DIR"]).exists())
