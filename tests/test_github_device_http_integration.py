"""GitHub device authorization through the isolated dashboard HTTP boundary."""

from __future__ import annotations

import http.cookiejar
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

from adapters.local_ui import Viewer
from palimpsest.knowledge_accounts import GitHubDeviceLogin, SourceAccounts
from palimpsest.knowledge_sources import KnowledgeSources
from palimpsest.store import Store


class _Principal:
    def __init__(self, agent):
        self.agent = agent
        self.deployment = "github-http-fixture"
        self.workspace = "github-http-workspace"
        self.role = "admin"
        self.credential_id = f"credential-{agent}"


class _WorkspaceBackend:
    def __init__(self, accounts, principal):
        self.accounts = accounts
        self.principal = principal
        self.last_error = None

    def workspace(self, operation, args):
        try:
            if operation == "source_list":
                return self.accounts.knowledge.dispatch(operation, args, self.principal)
            return self.accounts.dispatch(operation, args, self.principal)
        except Exception as exc:
            self.last_error = repr(exc)
            raise

    def read(self, operation, args):
        if operation == "health":
            return {"status": "ok"}
        raise ValueError("unsupported fixture read")


class _FakeGitHub:
    calls: ClassVar[list] = []
    scope_revision: ClassVar[str] = "a" * 40
    scope_default_branch: ClassVar[str] = "main"
    branch_unavailable: ClassVar[bool] = False

    def __init__(self, token, *, principal=None):
        assert token == "fake-provider-token"
        self.principal = principal

    def repositories(self):
        type(self).calls.append(("repositories", self.principal))
        return [{"full_name": "example/project", "html_url": "https://github.com/example/project", "default_branch": type(self).scope_default_branch, "fork": False}]

    def branches(self, owner, repo):
        type(self).calls.append(("branches", owner, repo, self.principal))
        return [{"name": "main", "commit": {"sha": type(self).scope_revision}}]

    def repository_scope(self, owner, repo, ref):
        type(self).calls.append(("repository_scope", owner, repo, ref, self.principal))
        if type(self).branch_unavailable:
            from palimpsest.knowledge_connectors import ConnectorError

            raise ConnectorError("not found", status=404)
        return {"host": "github.com", "owner": owner, "repository": f"{owner}/{repo}", "repository_url": f"https://github.com/{owner}/{repo}", "is_fork": False, "upstream": None, "default_branch": type(self).scope_default_branch, "ref": ref, "revision_id": type(self).scope_revision}

    def repository(self, owner, repo, *, ref, **kwargs):
        type(self).calls.append(("repository", owner, repo, ref, self.principal))
        revision = type(self).scope_revision
        return {
            "files": [
                {
                    "external_id": "README.md",
                    "path": "README.md",
                    "title": "README.md",
                    "mime": "text/markdown",
                    "revision": revision,
                    "content": "A disposable repository fixture for source indexing.\n",
                    "acl": [self.principal],
                }
            ],
            "target_commit": revision,
            "complete": True,
            "reconciled": True,
        }


class _FakeProcess:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.status = None
        self.pid = os.getpid()
        read_fd, write_fd = os.pipe()
        os.write(
            write_fd,
            b"Open https://github.com/login/device and enter code QWER-1234\n",
        )
        os.close(write_fd)
        self.stdout = os.fdopen(read_fd, "rb")

    def poll(self):
        return self.status

    def wait(self):
        return self.status or 0


class GitHubDeviceHTTPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = Store(root / "knowledge.sqlite3", namespace="ns", workspace="ws")
        self.knowledge = KnowledgeSources(self.store)
        self.knowledge.initialize()
        self.reader_principal = _Principal("reader")
        self.admin_principal = _Principal("manager")
        self.reader_accounts = SourceAccounts(
            self.store,
            self.knowledge,
            root / "reader-accounts.json",
            credential_resolver=lambda ref, principal: None,
        )
        self.auth_process = None

        def start_process(*args, **kwargs):
            self.auth_process = _FakeProcess(*args, **kwargs)
            return self.auth_process

        login = GitHubDeviceLogin(
            root / "github-profiles",
            gh_executable="fixture-gh",
            vault_store=lambda principal, token, metadata: "vault:manager-github",
            popen_factory=start_process,
            run_factory=lambda *args, **kwargs: SimpleNamespace(
                stdout=b"fake-provider-token"
            ),
        )
        self.admin_accounts = SourceAccounts(
            self.store,
            self.knowledge,
            root / "admin-accounts.json",
            credential_resolver=lambda ref, principal: (
                "fake-provider-token" if ref == "vault:manager-github" else None
            ),
            github_login=login,
        )
        self.reader_backend = _WorkspaceBackend(
            self.reader_accounts, self.reader_principal
        )
        self.admin_backend = _WorkspaceBackend(
            self.admin_accounts, self.admin_principal
        )
        self.server = Viewer(
            0,
            self.reader_backend,
            root / "viewer-code",
            admin_backend=self.admin_backend,
            admin_code_file=root / "admin-code",
        )
        listener = threading.Thread(target=self.server.serve_forever, daemon=True)
        listener.start()
        self.addCleanup(listener.join, 2)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def post(self, path, body):
        request = urllib.request.Request(
            self.origin + path,
            json.dumps(body).encode(),
            {
                "Content-Type": "application/json",
                "Origin": self.origin,
                "X-Palimpsest-UI": "1",
            },
        )
        try:
            response = self.client.open(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.load(response)

    def call(self, operation, args=None):
        return self.post("/api/knowledge", {"operation": operation, "args": args or {}})

    def login_viewer(self):
        return self.post("/api/login", {"code": self.server.code})

    def login_admin(self):
        return self.post("/api/admin-login", {"code": self.server.admin_code})

    def test_authorize_browse_attach_and_index_are_admin_scoped(self):
        self.login_viewer()
        status, visible = self.call("source_accounts")
        self.assertEqual(status, 200)
        self.assertFalse(visible["can_manage"])
        self.assertTrue(
            all(not row.get("capabilities") for row in visible["providers"])
        )
        self.assertEqual(self.call("source_authorize", {"provider": "github"})[0], 403)
        self.assertEqual(self.call("source_browse", {"account_id": "x"})[0], 403)

        self.assertEqual(self.login_admin()[0], 200)
        status, providers = self.call("source_accounts")
        self.assertEqual(status, 200)
        github = next(
            row for row in providers["providers"] if row["provider"] == "github"
        )
        self.assertTrue(github["capabilities"]["can_authorize"])

        status, pending = self.call(
            "source_authorize", {"provider": "github", "action": "begin"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(pending["verification_uri"], "https://github.com/login/device")
        self.assertEqual(pending["user_code"], "QWER-1234")
        self.assertNotIn("token", json.dumps(pending).lower())
        self.assertEqual(self.auth_process.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(self.auth_process.args[0][-12:], [
            "fixture-gh", "auth", "login", "--web", "--hostname", "github.com",
            "--git-protocol", "https", "--skip-ssh-key", "--scopes", "repo",
            "--insecure-storage",
        ])
        self.auth_process.status = 0
        status, connected = self.call(
            "source_authorization", {"authorization_id": pending["authorization_id"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(connected["state"], "connected")
        self.assertNotIn("credential_ref", connected)

        status, accounts = self.call("source_accounts")
        account = next(
            row for row in accounts["accounts"] if row["provider"] == "github"
        )
        self.assertTrue(account["capabilities"]["can_browse"])
        self.assertNotIn("credential_ref", account)
        account_id = account["account_id"]

        with patch("palimpsest.knowledge_accounts.GitHubClient", _FakeGitHub):
            status, repos = self.call(
                "source_browse", {"account_id": account_id, "kind": "repositories"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(repos["selections"][0]["host"], "github.com")
            self.assertEqual(repos["selections"][0]["default_branch"], "main")
            self.assertFalse(repos["selections"][0]["is_fork"])
            self.assertIs(repos["selections"][0]["scope_review_available"], True)
            repo_id = repos["selections"][0]["selection_id"]
            status, branches = self.call(
                "source_browse",
                {
                    "account_id": account_id,
                    "kind": "branches",
                    "repository_selection_id": repo_id,
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(branches["selections"][0]["ref"], "main")
            self.assertEqual(branches["selections"][0]["revision_id"], "a" * 40)
            self.assertTrue(branches["selections"][0]["is_default"])
            self.assertIs(branches["selections"][0]["scope_review_available"], True)
            branch_id = branches["selections"][0]["selection_id"]
            _FakeGitHub.scope_revision = "b" * 40
            status, changed = self.call(
                "source_attach", {"account_id": account_id, "selection_id": branch_id}
            )
            self.assertEqual(status, 200, (changed, self.admin_backend.last_error))
            self.assertEqual(changed.get("state"), "scope_changed")
            self.assertEqual(changed.get("code"), "repository_scope_changed")
            self.assertIs(changed.get("changed"), False)
            with self.store._connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM source_account_bindings").fetchone()[0], 0)
            _FakeGitHub.scope_revision = "a" * 40
            _FakeGitHub.scope_default_branch = "trunk"
            status, changed = self.call(
                "source_attach", {"account_id": account_id, "selection_id": branch_id}
            )
            self.assertEqual(status, 200)
            self.assertEqual(changed.get("code"), "repository_scope_changed")
            _FakeGitHub.branch_unavailable = True
            status, changed = self.call(
                "source_attach", {"account_id": account_id, "selection_id": branch_id}
            )
            self.assertEqual(status, 200)
            self.assertEqual(changed.get("code"), "repository_scope_changed")
            _FakeGitHub.branch_unavailable = False
            _FakeGitHub.scope_revision = "c" * 40
            _FakeGitHub.scope_default_branch = "trunk"
            status, repos = self.call(
                "source_browse", {"account_id": account_id, "kind": "repositories"}
            )
            self.assertEqual(status, 200)
            repo_id = repos["selections"][0]["selection_id"]
            status, branches = self.call(
                "source_browse",
                {"account_id": account_id, "kind": "branches", "repository_selection_id": repo_id},
            )
            self.assertEqual(status, 200)
            self.assertEqual(branches["selections"][0]["revision_id"], "c" * 40)
            branch_id = branches["selections"][0]["selection_id"]
            status, attached = self.call(
                "source_attach", {"account_id": account_id, "selection_id": branch_id}
            )
            self.assertEqual(status, 200, (attached, self.admin_backend.last_error))
            self.assertIn("source_id", attached, (attached, self.admin_backend.last_error))
            source_id = attached["source_id"]
            status, delta = self.call(
                "source_refresh", {"source_id": source_id, "expected_generation": 0}
            )
            self.assertEqual(status, 200)
            self.assertEqual(delta["revision"], "c" * 40)
            self.assertFalse(delta["partial"])
            with self.store._connection() as db:
                source = db.execute(
                    "SELECT generation,acl_json FROM knowledge_sources WHERE id=?",
                    (source_id,),
                ).fetchone()
                doc = db.execute(
                    "SELECT path,state FROM knowledge_documents WHERE source_id=?",
                    (source_id,),
                ).fetchone()
            self.assertEqual(source["generation"], 1)
            self.assertIn('"agent":"manager"', source["acl_json"])
            self.assertNotIn('"workspace":"ws"', source["acl_json"])
            self.assertEqual((doc["path"], doc["state"]), ("README.md", "active"))

        with self.server.lock:
            self.server.admin_sessions.clear()
        status, reader_sources = self.call("source_list")
        self.assertEqual(status, 200)
        self.assertEqual(reader_sources["sources"], [])

    def test_late_cli_device_code_is_returned_by_followup_pending_poll(self):
        from palimpsest.knowledge_accounts import KnowledgeAccounts

        read_fd, write_fd = os.pipe()

        class DelayedProcess:
            def __init__(self, *args, **kwargs):
                self.stdout = os.fdopen(read_fd, "rb")
                self.pid = os.getpid()

            def poll(self):
                return None

        login = GitHubDeviceLogin(
            Path(self.tmp.name) / "delayed-profiles",
            vault_store=lambda *args: "unused",
            popen_factory=DelayedProcess,
        )
        try:
            first = login.begin(self.admin_principal)
            self.assertEqual(first["state"], "pending")
            self.assertNotIn("user_code", first)
            os.write(
                write_fd,
                b"Open https://github.com/login/device and enter code LATE-4321\n",
            )
            second = login.poll(self.admin_principal, first["authorization_id"])
            self.assertEqual(second["state"], "pending")
            self.assertEqual(
                second["verification_uri"], "https://github.com/login/device"
            )
            self.assertEqual(second["user_code"], "LATE-4321")
        finally:
            os.close(write_fd)
            job = login.jobs.get(KnowledgeAccounts.owner_key(self.admin_principal))
            if job and job["process"].stdout:
                job["process"].stdout.close()


if __name__ == "__main__":
    unittest.main()
