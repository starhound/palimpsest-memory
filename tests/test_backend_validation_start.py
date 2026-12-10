"""Validation-only HTTP startup must not mutate a valid authority."""
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch

from adapters import global_http
from palimpsest import extension_migrations
from palimpsest.service import Service
from palimpsest.store import Store

TOKEN = "validation-start-fixture-token"


class BackendValidationStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "authority.sqlite3"
        store = Store(self.db)
        row = store.remember("retained startup validation marker", "fixture")
        self.record_id = row["id"]
        self.service = Service(store)
        self.service.security.provision("fixture", "validation", "global", "admin", token=TOKEN)
        self.opener = build_opener(ProxyHandler({}))

    def files(self):
        return {p.name: p.read_bytes() for p in self.db.parent.iterdir() if p.is_file()}

    def request(self, server, operation, args=None, token=TOKEN):
        req = Request(f"http://127.0.0.1:{server.server_port}/v1/dispatch",
                      data=json.dumps({"operation": operation, "args": args or {}}).encode(),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def start(self, *, validation_only=False):
        return global_http.serve(self.db, "127.0.0.1", 0, TOKEN, validation_only=validation_only)

    def test_authenticated_validation_only_serves_retained_inspection_without_writes(self):
        # An isolated recovery copy does not carry the active authority lock.
        lock = self.db.with_name(self.db.name + ".service-mode.json.lock")
        lock.unlink()
        before = self.files()
        server = self.start(validation_only=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertEqual(self.files(), before)
            url = f"http://127.0.0.1:{server.server_port}/v1/health"
            req = Request(url, headers={"Authorization": "Bearer " + TOKEN})
            with self.opener.open(req, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["engine"], "Palimpsest")
            status, result = self.request(server, "inspect", {"id": self.record_id})
            self.assertEqual(status, 200)
            self.assertEqual(result["result"]["id"], self.record_id)
            self.assertEqual(result["result"]["content"], "retained startup validation marker")
            self.assertEqual(self.request(server, "health", token="wrong-token")[0], 401)
            self.assertEqual(self.request(server, "remember", {"content": "refuse this", "source": "fixture"})[0], 403)
            self.assertEqual(self.files(), before)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertEqual(self.files(), before)
        with global_http.serve(self.db, "127.0.0.1", 0, TOKEN):
            started = self.files()
            self.assertEqual(started.pop(lock.name), b"")
            self.assertEqual(started, before)

    def test_validation_only_refuses_missing_database_without_creating_files(self):
        missing = self.db.parent / "missing.sqlite3"
        before = self.files()
        with self.assertRaises(FileNotFoundError):
            global_http.serve(missing, "127.0.0.1", 0, TOKEN, validation_only=True)
        self.assertEqual(self.files(), before)

    def test_validation_refuses_extension_adoption_before_listener_or_mutation(self):
        # Keep the exact extension tables, remove only the adoption ledger.
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE service_schema_checkpoints")
            db.commit()
        before = self.files()
        with patch.object(global_http, "_GracefulGlobalHTTPServer") as bind:
            with self.assertRaises(extension_migrations.ExtensionCompatibilityError):
                self.start(validation_only=True)
            bind.assert_not_called()
        self.assertEqual(self.files(), before)

        def names():
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                return {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}

        missing = names()
        # Ordinary startup is allowed to adopt this supported legacy layout.
        # Inspect the first delta before sending any HTTP, so it cannot be audit.
        with global_http.serve(self.db, "127.0.0.1", 0, TOKEN):
            self.assertEqual(names() - missing, {
                extension_migrations.TABLE, *extension_migrations.TRIGGERS,
                "sqlite_autoindex_service_schema_checkpoints_1",
            })
            self.assertNotEqual(self.db.read_bytes(), before[self.db.name])

    def test_validation_refuses_wal_header_with_no_sidecars_before_open(self):
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        before = self.files()
        self.assertFalse(any(name.endswith(("-wal", "-shm")) for name in before))
        with patch.object(Service, "open_database") as open_database:
            with self.assertRaisesRegex(ValueError, "rollback-journal"):
                self.start(validation_only=True)
            open_database.assert_not_called()
        self.assertEqual(self.files(), before)


    def test_validation_rejects_pending_journal_without_sqlite_or_cleanup(self):
        pending = self.db.with_name(self.db.name + "-journal")
        pending.write_bytes(b"synthetic unfinished transaction")
        before = self.files()
        with patch.object(Service, "open_database") as open_database:
            with self.assertRaisesRegex(ValueError, "journal sidecars"):
                self.start(validation_only=True)
            open_database.assert_not_called()
        self.assertEqual(self.files(), before)

    def test_validation_never_provisions_a_new_credential(self):
        empty = self.db.with_name("unprovisioned.sqlite3")
        Service.open_database(empty)
        before = self.files()
        with patch.object(global_http, "_GracefulGlobalHTTPServer") as bind:
            with self.assertRaisesRegex(RuntimeError, "requires existing credentials"):
                global_http.serve(empty, "127.0.0.1", 0, TOKEN, validation_only=True)
            bind.assert_not_called()
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
