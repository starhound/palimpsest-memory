"""Transport and storage checks for the explicit degraded Store mode."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from adapters import global_http, palimpsest_mcp_http
from adapters.global_http import serve
from palimpsest import operator_mode
from palimpsest.operator_mode import ModeConflict
from palimpsest.service import DegradedReadOnlyError, Service
from palimpsest.store import Store


class NormalModeCompatibilityTests(unittest.TestCase):
    def test_unconfigured_normal_store_in_group_writable_directory(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "shared-project"
            folder.mkdir(mode=0o775)
            folder.chmod(0o775)
            database = folder / "memory.sqlite3"
            service = Service(Store(database))
            result = service.dispatch(
                "remember", {"content": "normal compatibility", "source": "test"}
            )
            self.assertTrue(result)
            self.assertEqual(
                service.dispatch("health", {})["service_mode"]["desired_mode"], "normal"
            )
            self.assertFalse(
                service.dispatch("health", {})["service_mode"]["mode_configurable"]
            )

    def test_direct_store_honors_explicit_operator_environment_before_database_creation(
        self,
    ):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "mode.json"
            operator_mode.configure(
                target,
                desired_mode="degraded_read_only",
                reason="incident",
                expected_revision=0,
                principal=SimpleNamespace(
                    agent="admin", deployment="test", workspace="global"
                ),
            )
            database = Path(root) / "absent.sqlite3"
            with patch.dict(os.environ, {"PALIMPSEST_SERVICE_MODE_FILE": str(target)}):
                with self.assertRaises(DegradedReadOnlyError):
                    Store(database)
            self.assertFalse(database.exists())

    def test_unprotected_mode_location_refuses_configuration_and_never_ignores_state(
        self,
    ):
        from contracts.operations import ContractError

        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "shared-project"
            folder.mkdir(mode=0o775)
            folder.chmod(0o775)
            target = folder / "mode.json"
            self.assertFalse(operator_mode.configurable(target))
            with self.assertRaises(ContractError):
                operator_mode.configure(
                    target,
                    desired_mode="degraded_read_only",
                    reason="test",
                    expected_revision=0,
                    principal=None,
                )
            target.write_text("{}")
            target.chmod(0o600)
            with self.assertRaises(ContractError):
                operator_mode.read(target)
            with self.assertRaises(ContractError), operator_mode.writer_lease(target):
                self.fail("unprotected existing operator state must refuse")


class DegradedServiceModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = Path(self.tmp.name) / "authority.sqlite3"
        self.namespace = "cloud-hermes/default"
        self.workspace = "workspace-mode"
        self.token = "local-only-mode-admin-token"
        self.reader_token = "local-only-mode-reader-token"
        service = Service(
            Store(self.database, namespace=self.namespace, workspace=self.workspace),
            require_principal=True,
        )
        self.owner = service.security.provision(
            "mode-owner", "test", self.workspace, "admin", token=self.token
        )
        self.reader = service.security.provision(
            "mode-reader", "test", self.workspace, "agent", token=self.reader_token
        )
        self.principal = service.security.authenticate(
            self.token, workspace=self.workspace
        )
        self.memory = service.dispatch(
            "remember",
            {"content": "readonly admission fixture", "source": "test"},
            principal=self.principal,
        )
        self.repository = Path(self.tmp.name) / "repo"
        self.repository.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repository)], check=True)
        (self.repository / "example.py").write_text(
            "def degraded_mode_fixture():\n    return 1\n"
        )
        subprocess.run(
            ["git", "-C", str(self.repository), "add", "example.py"], check=True
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repository),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        service.dispatch(
            "code_index_repository",
            {"path": str(self.repository)},
            principal=self.principal,
        )

    def db_hash(self):
        return hashlib.sha256(self.database.read_bytes()).hexdigest()

    def start_http(self):
        server = serve(
            self.database,
            "127.0.0.1",
            0,
            self.token,
            workspace=self.workspace,
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(
            lambda: (server.shutdown(), server.server_close(), worker.join(timeout=3))
        )
        return server

    def request(self, server, operation, args=None, token=None, path="/v1/dispatch"):
        request = Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=json.dumps({"operation": operation, "args": args or {}}).encode(),
            headers={
                "Authorization": "Bearer " + (token or self.token),
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_authenticated_http_configuration_restarts_as_read_only_and_refuses_writes(
        self,
    ):
        server = self.start_http()
        before_configure = self.db_hash()
        config_service = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            initialize=False,
            force_read_only=True,
        )
        reader = config_service.security.authenticate(
            self.reader_token, workspace=self.workspace
        )
        with self.assertRaises(PermissionError):
            config_service.configure_service_mode(
                "degraded_read_only", "unauthorized attempt", 0, reader
            )
        self.assertFalse(Path(str(self.database) + ".service-mode.json").exists())

        command = [
            sys.executable,
            "-m",
            "palimpsest.cli",
            "--db",
            str(self.database),
            "--namespace",
            self.namespace,
            "--workspace",
            self.workspace,
            "service-mode-configure",
            "--token",
            self.token,
            "--desired-mode",
            "degraded_read_only",
            "--reason",
            "authoritative store incident test",
            "--expected-revision",
            "0",
        ]
        configured = json.loads(
            subprocess.run(
                command,
                cwd=Path(__file__).resolve().parents[1],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        self.assertEqual(configured["effective_mode"], "read_only_store")
        self.assertEqual(configured["desired_mode"], "degraded_read_only")
        self.assertTrue(configured["restart_required"])
        self.assertEqual(self.db_hash(), before_configure)
        # Its SQLite handle stays writable until restart, but the durable
        # operator mode immediately fences dispatches in the live process.
        status, health = self.request(server, "health")
        self.assertEqual(status, 200)
        self.assertEqual(health["result"]["service_mode"]["effective_mode"], "normal")
        self.assertEqual(
            health["result"]["service_mode"]["desired_mode"], "degraded_read_only"
        )
        self.assertTrue(health["result"]["service_mode"]["new_writes_refused"])
        status, refused = self.request(
            server,
            "remember",
            {"content": "must be refused before restart", "source": "test"},
        )
        self.assertEqual(status, 503)
        self.assertEqual(refused["error"]["code"], "degraded_read_only")
        self.assertEqual(self.db_hash(), before_configure)
        sidecar = Path(str(self.database) + ".service-mode.json")
        self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            json.loads(sidecar.read_text())["reason"],
            "authoritative store incident test",
        )

        server.shutdown()
        server.server_close()
        before_ro_start = self.db_hash()
        restarted = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            require_principal=True,
        )
        self.assertTrue(restarted.store.read_only)
        self.assertEqual(restarted.effective_mode, "degraded_read_only")
        admin = restarted.security.authenticate(self.token, workspace=self.workspace)
        self.assertEqual(
            restarted.dispatch("inspect", {"id": self.memory["id"]}, principal=admin)[
                "content"
            ],
            "readonly admission fixture",
        )
        self.assertEqual(
            restarted.service_mode_read(admin)["desired_mode"], "degraded_read_only"
        )
        self.assertIsNotNone(restarted.code_index)
        self.assertEqual(
            restarted.dispatch(
                "code_index_status", {"path": str(self.repository)}, principal=admin
            )["repository"]["path"],
            str(self.repository.resolve()),
        )
        self.assertEqual(self.db_hash(), before_ro_start)
        before_reads = self.db_hash()
        for operation, args in (
            (
                "capture_consent_set",
                {
                    "state": "paused",
                    "denied_categories": [],
                    "retention": "no_capture",
                    "existing_history": "retain",
                    "source": "incident",
                    "expected_version": 0,
                },
            ),
            (
                "engine_settings_update",
                {"expected_version": "fixture", "changes": {"embedding_timeout": 1}},
            ),
            ("code_index_repository", {"path": str(self.repository)}),
            ("forget_cleanup_process", {"limit": 10}),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(DegradedReadOnlyError) as refused:
                    restarted.dispatch(operation, args, principal=admin)
                self.assertEqual(
                    getattr(refused.exception, "code", None), "degraded_read_only"
                )
        self.assertEqual(self.db_hash(), before_reads)

        restarted_server = self.start_http()
        health_status, health = self.request(restarted_server, "health")
        self.assertEqual(health_status, 200)
        self.assertEqual(
            health["result"]["service_mode"]["effective_mode"], "degraded_read_only"
        )
        self.assertEqual(
            self.request(restarted_server, "inspect", {"id": self.memory["id"]})[0], 200
        )
        http_writes = (
            (
                "capture_consent_set",
                {
                    "state": "paused",
                    "denied_categories": [],
                    "retention": "no_capture",
                    "existing_history": "retain",
                    "source": "incident",
                    "expected_version": 0,
                },
            ),
            (
                "engine_settings_update",
                {"expected_version": "fixture", "changes": {"embedding_timeout": 1}},
            ),
            ("code_index_repository", {"path": str(self.repository)}),
            ("forget_cleanup_process", {"limit": 10}),
        )
        for operation, args in http_writes:
            status, refused = self.request(restarted_server, operation, args)
            self.assertEqual(status, 503, operation)
            self.assertEqual(refused["error"]["code"], "degraded_read_only", operation)
        for endpoint in ("/v1/collection-activity", "/v1/graph-activity"):
            status, body = self.request(restarted_server, "unused", {}, path=endpoint)
            self.assertEqual(status, 503)
            self.assertEqual(body["error"]["code"], "degraded_read_only")
        status, secret_refusal = self.request(
            restarted_server,
            "unused",
            {
                "provider": "google_drive",
                "client_id": "synthetic",
                "client_secret": "synthetic",
            },
            path="/v1/source-oauth-configure",
        )
        self.assertEqual(status, 503)
        self.assertEqual(secret_refusal["error"]["code"], "degraded_read_only")
        self.assertFalse(Path(str(self.database) + ".activity").exists())
        self.assertEqual(self.db_hash(), before_reads)

    def test_degraded_mcp_health_reads_and_mutation_tool_refuses_without_audit_write(
        self,
    ):
        import asyncio

        import httpx

        from adapters import palimpsest_mcp

        service = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            require_principal=True,
        )
        admin = service.security.authenticate(self.token, workspace=self.workspace)
        service.configure_service_mode(
            "degraded_read_only", "MCP incident test", 0, admin
        )
        readonly = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            require_principal=True,
        )
        before = self.db_hash()

        async def exercise():
            with (
                patch.object(palimpsest_mcp, "_service", None),
                patch.object(palimpsest_mcp.mcp, "_session_manager", None),
                patch.object(palimpsest_mcp.mcp.settings, "stateless_http", False),
                patch.object(palimpsest_mcp.mcp.settings, "json_response", False),
            ):
                app = palimpsest_mcp_http.create_app(readonly)
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://localhost:8000",
                    ) as client:
                        headers = {
                            "Authorization": "Bearer " + self.token,
                            "Accept": "application/json, text/event-stream",
                            "MCP-Protocol-Version": "2025-03-26",
                        }
                        read = await client.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "memory_health", "arguments": {}},
                            },
                            headers=headers,
                        )
                        self.assertEqual(read.status_code, 200, read.text)
                        self.assertFalse(read.json()["result"].get("isError", False))
                        write = await client.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {
                                    "name": "memory_capture_consent_set",
                                    "arguments": {
                                        "state": "paused",
                                        "denied_categories": [],
                                        "retention": "no_capture",
                                        "existing_history": "retain",
                                        "source": "incident",
                                        "expected_version": 0,
                                    },
                                },
                            },
                            headers=headers,
                        )
                        self.assertEqual(write.status_code, 200, write.text)
                        result = write.json()["result"]
                        self.assertTrue(result.get("isError", False), write.text)
                        self.assertIn(
                            "writes are disabled by the admitted read-only Store mode",
                            json.dumps(result),
                        )

        asyncio.run(exercise())
        self.assertEqual(self.db_hash(), before)

    def test_mode_cas_actor_and_restart_back_to_normal_are_explicit(self):
        service = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            require_principal=True,
        )
        admin = service.security.authenticate(self.token, workspace=self.workspace)
        reader = service.security.authenticate(
            self.reader_token, workspace=self.workspace
        )
        before_status = self.db_hash()
        initial = service.service_mode_read(admin)
        self.assertEqual(initial["revision"], 0)
        self.assertEqual(initial["desired_mode"], "normal")
        self.assertFalse(Path(str(self.database) + ".service-mode.json").exists())
        self.assertEqual(self.db_hash(), before_status)
        with self.assertRaises(PermissionError):
            service.configure_service_mode(
                "degraded_read_only", "forged role ignored", 0, reader
            )
        forged = replace(admin, credential_id="not-a-live-registry-credential")
        with self.assertRaises(PermissionError):
            service.configure_service_mode(
                "degraded_read_only", "forged credential ignored", 0, forged
            )
        self.assertFalse(Path(str(self.database) + ".service-mode.json").exists())
        result = service.configure_service_mode(
            "degraded_read_only", "start safe read mode", 0, admin
        )
        self.assertTrue(result["restart_required"])
        self.assertEqual(result["actor"]["agent"], "mode-owner")
        with self.assertRaises(ModeConflict) as stale:
            service.configure_service_mode(
                "normal", "stale operator revision", 0, admin
            )
        self.assertEqual(
            getattr(stale.exception, "code", None), "service_mode_conflict"
        )

        degraded = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            require_principal=True,
        )
        active_admin = degraded.security.authenticate(
            self.token, workspace=self.workspace
        )
        switched = degraded.configure_service_mode(
            "normal", "incident resolved; restart for writes", 1, active_admin
        )
        self.assertEqual(switched["effective_mode"], "degraded_read_only")
        self.assertEqual(switched["desired_mode"], "normal")
        self.assertTrue(switched["restart_required"])
        with self.assertRaises(DegradedReadOnlyError):
            degraded.dispatch(
                "remember",
                {"content": "must remain read-only until restart", "source": "test"},
                principal=active_admin,
            )
        normal = Service.open_database(
            self.database, namespace=self.namespace, workspace=self.workspace
        )
        self.assertFalse(normal.store.read_only)
        self.assertEqual(normal.effective_mode, "normal")

    def test_live_mode_flip_fences_new_dispatches_and_waits_for_admitted_write(self):
        service = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            require_principal=True,
        )
        admin = service.security.authenticate(self.token, workspace=self.workspace)
        self.assertTrue(service.writes_enabled())
        transition_started = threading.Event()
        transition_finished = threading.Event()
        exclusive_lock_attempted = threading.Event()
        errors = []

        def switch_mode():
            transition_started.set()
            try:
                service.configure_service_mode(
                    "degraded_read_only",
                    "serialize admitted writer before fencing",
                    0,
                    admin,
                )
            except Exception as exc:  # surfaced in the asserting thread
                errors.append(exc)
            finally:
                transition_finished.set()

        mode_path = Path(str(self.database) + ".service-mode.json")
        lock_path = Path(str(mode_path) + ".lock")
        stable_lock_inode = lock_path.stat().st_ino
        original_lock = operator_mode._lock

        def observe_exclusive_attempt(path, *, exclusive=True, **kwargs):
            if exclusive:
                exclusive_lock_attempted.set()
            return original_lock(path, exclusive=exclusive, **kwargs)

        with service.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=content WHERE id=?", (self.memory["id"],)
            )
            with patch.object(operator_mode, "_lock", observe_exclusive_attempt):
                transition = threading.Thread(target=switch_mode)
                transition.start()
                self.assertTrue(transition_started.wait(1))
                self.assertTrue(exclusive_lock_attempted.wait(1))
                self.assertFalse(transition_finished.wait(0.1))
                self.assertFalse(mode_path.exists())
        self.assertTrue(transition_finished.wait(2))
        transition.join(2)
        self.assertFalse(errors)
        self.assertEqual(lock_path.stat().st_ino, stable_lock_inode)
        self.assertFalse(service.writes_enabled())
        self.assertTrue(service.service_mode_read(admin)["new_writes_refused"])
        with self.assertRaises(DegradedReadOnlyError):
            service.dispatch(
                "remember",
                {"content": "live mode fence", "source": "test"},
                principal=admin,
            )
        with self.assertRaises(DegradedReadOnlyError):
            service.store.remember("direct Store maintenance bypass", "test")

    def test_degraded_startup_and_source_reads_are_schema_vault_and_scheduler_free(
        self,
    ):
        import sqlite3

        vault = Path(self.tmp.name) / "private" / "vault.json"
        config = Path(self.tmp.name) / "private" / "accounts.json"
        before = self.db_hash()
        with patch.dict(
            "os.environ",
            {
                "PALIMPSEST_SOURCE_ACCOUNTS_VAULT": str(vault),
                "PALIMPSEST_SOURCE_ACCOUNTS_CONFIG": str(config),
            },
        ):
            degraded = Service.open_database(
                self.database,
                namespace=self.namespace,
                workspace=self.workspace,
                require_principal=True,
                mode_path=Path(self.tmp.name) / "not-configured.json",
                # A read-only selected startup can be explicit and has no sidecar writes.
                force_read_only=True,
            )
            principal = degraded.security.authenticate(
                self.token, workspace=self.workspace
            )
            status = degraded.dispatch("health", {}, principal=principal)
            self.assertEqual(
                status["service_mode"]["effective_mode"], "read_only_store"
            )
            self.assertFalse(
                status["service_mode"]["database_writes_in_effective_mode"]
            )
            self.assertEqual(
                degraded.dispatch("knowledge_status", {}, principal=principal)[
                    "initialized"
                ],
                False,
            )
            self.assertEqual(
                degraded.dispatch("source_accounts", {}, principal=principal)[
                    "bindings"
                ],
                [],
            )
            from palimpsest.source_refresh import start_source_refresh

            self.assertIsNone(start_source_refresh(degraded))
            self.assertFalse(
                any(
                    t.name == "palimpsest-source-refresh" for t in threading.enumerate()
                )
            )
            self.assertFalse(vault.exists())
            self.assertFalse(config.exists())
            with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)) as db, db:
                names = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
            self.assertFalse(
                any(
                    name.startswith(
                        ("knowledge_", "source_account_", "source_refresh_")
                    )
                    for name in names
                )
            )
        self.assertEqual(self.db_hash(), before)

    def test_force_read_only_status_reports_actual_store_capability(self):
        service = Service.open_database(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            force_read_only=True,
            mode_path=Path(self.tmp.name) / "no-sidecar.json",
        )
        status = service.dispatch("health", {})["service_mode"]
        self.assertEqual(status["effective_mode"], "read_only_store")
        self.assertFalse(status["database_writes_in_effective_mode"])

    def test_ingestion_deadline_bounds_wait_for_operator_writer_fence(self):
        import sqlite3
        import time

        store = Store(
            self.database,
            namespace=self.namespace,
            workspace=self.workspace,
            initialize=False,
        )
        ready, release = threading.Event(), threading.Event()

        def hold_operator_fence():
            with operator_mode._lock(operator_mode.default_path(self.database)):
                ready.set()
                release.wait(3)

        holder = threading.Thread(target=hold_operator_fence, daemon=True)
        holder.start()
        try:
            self.assertTrue(ready.wait(2))
            start = time.monotonic()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                with store.unit_of_work(deadline=start + 0.05):
                    self.fail("expired writer must not enter a transaction")
            self.assertLess(time.monotonic() - start, 1.0)
        finally:
            release.set()
            holder.join(3)

    def test_writable_existing_store_keeps_normal_research_capabilities(self):
        service = Service(
            Store(
                self.database,
                namespace=self.namespace,
                workspace=self.workspace,
                initialize=False,
            ),
            require_principal=True,
        )
        self.assertIsNotNone(service.research)
        self.assertIsNotNone(service.improvements)
        self.assertIsNotNone(service.code_index)
        self.assertEqual(service._service_mode_status()["effective_mode"], "normal")

    def test_degraded_http_and_mcp_entrypoints_skip_scheduler_and_preserve_drain_flags(
        self,
    ):
        import sqlite3

        normal = Service.open_database(
            self.database, namespace=self.namespace, workspace=self.workspace
        )
        principal = normal.security.authenticate(self.token, workspace=self.workspace)
        normal.configure_service_mode(
            "degraded_read_only", "isolated entrypoint test", 0, principal
        )
        before = self.db_hash()
        vault = Path(self.tmp.name) / "private" / "vault.json"
        config = Path(self.tmp.name) / "private" / "accounts.json"
        environment = {
            "PALIMPSEST_SERVICE_MODE_FILE": str(
                Path(str(self.database) + ".service-mode.json")
            ),
            "PALIMPSEST_SOURCE_ACCOUNTS_VAULT": str(vault),
            "PALIMPSEST_SOURCE_ACCOUNTS_CONFIG": str(config),
            "PALIMPSEST_WORKSPACE": self.workspace,
            "PALIMPSEST_NAMESPACE": self.namespace,
        }
        with patch.dict(os.environ, environment):
            with patch(
                "palimpsest.source_refresh.start_source_refresh"
            ) as start_refresh:
                with (
                    patch.object(
                        sys,
                        "argv",
                        [
                            "palimpsest-http",
                            "--db",
                            str(self.database),
                            "--token",
                            self.token,
                            "--port",
                            "0",
                        ],
                    ),
                    patch.object(global_http.BoundedHTTPServer, "serve_forever"),
                ):
                    global_http.main()
                start_refresh.assert_not_called()

                with (
                    patch.object(
                        sys,
                        "argv",
                        [
                            "palimpsest-mcp-http",
                            "--db",
                            str(self.database),
                            "--workspace",
                            self.workspace,
                            "--drain-on-exit",
                            "--_supervised-server-child",
                            "--drain-timeout-ms",
                            "321",
                        ],
                    ),
                    patch.object(
                        palimpsest_mcp_http, "_install_supervisor_parent_watchdog"
                    ),
                    patch.object(
                        palimpsest_mcp_http, "_supervise_cli_child"
                    ) as supervise,
                    patch.object(palimpsest_mcp_http, "create_app") as create_app,
                    patch.object(
                        palimpsest_mcp_http, "create_uvicorn_server"
                    ) as create_server,
                ):
                    create_app.return_value = object()
                    create_server.return_value = unittest.mock.Mock()
                    palimpsest_mcp_http.main()
                start_refresh.assert_not_called()
                supervise.assert_not_called()
                self.assertEqual(create_app.call_args.kwargs["drain_on_exit"], True)
                self.assertEqual(create_app.call_args.kwargs["drain_timeout_ms"], 321)
                self.assertIs(create_app.call_args.args[0].store.read_only, True)
                self.assertIs(create_server.call_args.args[0], create_app.return_value)
                create_server.return_value.run.assert_called_once_with()

        self.assertEqual(self.db_hash(), before)
        self.assertFalse(vault.exists())
        self.assertFalse(config.exists())
        with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)) as db, db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        self.assertFalse(
            tables.intersection(
                {
                    "knowledge_schema",
                    "source_account_profiles",
                    "source_account_bindings",
                    "source_refresh_jobs",
                }
            )
        )

    def test_degraded_sidecar_is_read_before_sqlite_open_and_duplicate_json_refuses(
        self,
    ):
        from types import SimpleNamespace

        missing_db = Path(self.tmp.name) / "absent" / "memory.sqlite3"
        mode_file = Path(self.tmp.name) / "operator-mode.json"
        operator_mode.configure(
            mode_file,
            desired_mode="degraded_read_only",
            reason="test incident",
            expected_revision=0,
            principal=SimpleNamespace(
                agent="test-admin", deployment="fixture", workspace=self.workspace
            ),
        )
        with self.assertRaises(FileNotFoundError):
            Service.open_database(
                missing_db,
                namespace=self.namespace,
                workspace=self.workspace,
                mode_path=mode_file,
            )
        self.assertFalse(missing_db.exists())
        self.assertFalse(missing_db.parent.exists())

        missing_config_parent = Path(self.tmp.name) / "absent-config" / "mode.json"
        with self.assertRaises(ValueError):
            Service.open_database(
                missing_db,
                namespace=self.namespace,
                workspace=self.workspace,
                mode_path=missing_config_parent,
            )
        self.assertFalse(missing_db.exists())
        self.assertFalse(missing_db.parent.exists())

        mode_file.write_text(
            '{"schema_version":"operator-service-mode-v1",'
            '"schema_version":"operator-service-mode-v1"}'
        )
        with self.assertRaises(ValueError):
            Service.open_database(
                missing_db,
                namespace=self.namespace,
                workspace=self.workspace,
                mode_path=mode_file,
            )
        self.assertFalse(missing_db.exists())
        self.assertFalse(missing_db.parent.exists())

    def test_mode_sidecar_symlink_is_refused_before_database_open(self):
        sidecar = Path(self.tmp.name) / "unsafe-mode.json"
        target = Path(self.tmp.name) / "external.json"
        target.write_text("{}")
        sidecar.symlink_to(target)
        absent_db = Path(self.tmp.name) / "must-not-be-created.sqlite3"
        with self.assertRaises(ValueError):
            Service.open_database(absent_db, mode_path=sidecar)
        self.assertFalse(absent_db.exists())


if __name__ == "__main__":
    unittest.main()
