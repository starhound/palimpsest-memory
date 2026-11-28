import tempfile
import unittest
from pathlib import Path
from palimpsest.native_search_backends import native_vector_backend_from_environment

P = "PALIMPSEST_NATIVE_VECTOR_"

class LifecycleTests(unittest.TestCase):
    def test_explicit_sqlite_selection_is_inert_and_reopens(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "derived.sqlite3"
            env = {P+"BACKEND": "sqlite3", P+"PATH": str(path), P+"DIMENSION": "2"}
            backend = native_vector_backend_from_environment(env)
            self.assertFalse(path.exists())
            self.assertFalse(backend.inspect()["ready"])
            self.assertFalse(path.exists())
            backend.initialize()
            backend.upsert("known", [1., 0.], {})
            backend.close()
            reopened = native_vector_backend_from_environment(env)
            self.assertEqual(reopened.get("known"), ([1., 0.], {}))
            self.assertTrue(reopened.inspect()["ready"])
            self.assertEqual(reopened.search([1., 0.])[0].key, "known")
            with self.assertRaises(ValueError):
                reopened.search([1., 0., 0.])
            reopened.initialize()
            reopened.delete("known")
            self.assertIsNone(reopened.get("known"))
            reopened.close()

    def test_report_is_bounded_aggregate_and_read_only(self):
        from palimpsest.backend_lifecycle import parity_report
        from palimpsest.vector_identity import identity
        from unittest.mock import Mock
        expected = identity({"content": "secret", "namespace": "ns", "workspace": "ws", "vector_revision": "r"}, "m", 2)
        left = Mock()
        right = Mock()
        left.inspect.return_value = right.inspect.return_value = {"ready": True, "reason": "ready"}
        left.get.return_value = right.get.return_value = ([1., 0.], expected)
        report = parity_report(left, right, [("secret-key", expected)])
        self.assertTrue(report["ready"])
        self.assertEqual(report["counts"]["compatible"], 1)
        self.assertNotIn("secret", str(report))
        self.assertNotIn("content_sha256", str(report))
        left.upsert.assert_not_called()
        right.delete.assert_not_called()
        for bad in (iter([]), [("k", expected)] * 1001, [("k", {})]):
            with self.assertRaises(ValueError):
                parity_report(left, right, bad)
        report = parity_report(left, right, [("k", expected), ("k", expected)])
        self.assertFalse(report["ready"])
        self.assertEqual(report["counts"]["ambiguous"], 2)
        for field in ("model_id", "namespace", "workspace", "source_revision", "content_sha256", "dimension"):
            changed = {**expected, field: "different"}
            right.get.return_value = ([1., 0.], changed)
            report = parity_report(left, right, [("k", expected)])
            self.assertEqual(report["counts"]["mismatch"], 1)
        right.get.return_value = None
        self.assertEqual(parity_report(left, right, [("k", expected)])["counts"]["missing"], 1)
        self.assertFalse(parity_report(left, right, [])["ready"])
        right.inspect.return_value = {"ready": False, "reason": "secret endpoint"}
        unavailable = parity_report(left, right, [("k", expected)])
        self.assertEqual(unavailable["counts"]["unavailable"], 1)
        self.assertNotIn("secret", str(unavailable))
        right.inspect.return_value = {"ready": True}
        right.get.side_effect = RuntimeError("endpoint secret")
        report = parity_report(left, right, [("k", expected)])
        self.assertEqual(report["counts"]["unavailable"], 1)
        self.assertNotIn("secret", str(report))

    def test_empty_sqlite_inspection_creates_no_tables(self):
        import sqlite3
        from palimpsest.backend_lifecycle import ExplicitSQLiteBackend
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.db"
            sqlite3.connect(path).close()
            backend = ExplicitSQLiteBackend(str(path), 2)
            self.assertFalse(backend.inspect()["ready"])
            db = sqlite3.connect(path)
            try:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
            finally:
                db.close()

    def test_restart_sqlite_native_sqlite_with_read_only_parity(self):
        import os
        import threading
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from tests import test_native_search_backends as fixture
        from palimpsest.research import ResearchLayer
        from palimpsest.store import Store
        from palimpsest.backend_lifecycle import parity_report
        from palimpsest.vector_identity import identity
        server = ThreadingHTTPServer(("127.0.0.1", 0), fixture.SearchNode)
        server.mode, server.api_key, server.vector_field = "normal", None, "vector"
        server.rows, server.calls, server.indexes, server.created = {}, [], {}, None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = {P+"BACKEND": "sqlite3", P+"PATH": str(Path(tmp)/"vectors.db"),
                       P+"DIMENSION": "2", "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1:9"}
                native = {P+"BACKEND": "elasticsearch", P+"URL": "http://127.0.0.1:"+str(server.server_port),
                          P+"INDEX": "switch-test", P+"DIMENSION": "2",
                          "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1:9"}
                expected = identity({"content": "private", "namespace": "ns", "workspace": "ws", "vector_revision": "r"}, "model", 2)
                with mock.patch("palimpsest.embedding_provider.RemoteGPUEmbeddingProvider.from_environment", return_value=object()):
                    with mock.patch.dict(os.environ, env, clear=True):
                        a = ResearchLayer(Store(str(Path(tmp)/"memory.db")))
                    self.assertFalse(Path(env[P+"PATH"]).exists())
                    a.vector_store.initialize()
                    a.vector_store.upsert("known", [1., 0.], expected)
                    a.vector_store.close()
                    with mock.patch.dict(os.environ, native, clear=True):
                        b = ResearchLayer(Store(str(Path(tmp)/"memory.db")))
                    self.assertEqual(server.calls, [])
                    self.assertFalse(b.vector_store.inspect()["ready"])
                    b.vector_store.initialize()
                    self.assertIsNone(b.vector_store.get("known"))
                    # Explicit fixture setup, not migration by the lifecycle code.
                    b.vector_store.upsert("known", [1., 0.], expected)
                    with mock.patch.dict(os.environ, env, clear=True):
                        reopened = ResearchLayer(Store(str(Path(tmp)/"memory.db")))
                    before = Path(env[P+"PATH"]).read_bytes()
                    server.calls = []
                    report = parity_report(reopened.vector_store, b.vector_store, [("known", expected)])
                    self.assertTrue(report["ready"])
                    self.assertEqual(before, Path(env[P+"PATH"]).read_bytes())
                    self.assertTrue(all(call[0] == "GET" for call in server.calls))
                    self.assertIsNone(getattr(b.vector_store, "retention_identity", lambda: None)())
                    reopened.vector_store.close()
                    b.vector_store.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_invalid_sqlite_config_and_write_admission(self):
        from palimpsest.native_search_backends import create_native_vector_backend
        for path in (None, "relative.db", ":memory:", "file:///local/db", ""):
            with self.subTest(path=path), self.assertRaises(ValueError):
                create_native_vector_backend("sqlite3", None, None, 2, path=path)
        with tempfile.TemporaryDirectory() as tmp:
            env = {P+"BACKEND": "sqlite3", P+"PATH": str(Path(tmp)/"v.db"), P+"DIMENSION": "2"}
            for extra in ({P+"URL": "secret"}, {P+"DIMENSION": "0"}, {P+"API_KEY": "secret"}):
                with self.assertRaises(ValueError):
                    native_vector_backend_from_environment({**env, **extra})
            store = native_vector_backend_from_environment(env)
            with self.assertRaises(RuntimeError):
                store.upsert("k", [1., 0.])
            store.initialize()
            with self.assertRaises(ValueError):
                store.upsert("k", [1., 0., 0.])
            store.close()

    def test_cli_inspection_and_report_without_writes(self):
        import json
        import os
        import subprocess
        import sys
        from palimpsest.vector_identity import identity
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cli.db"
            env = {P+"BACKEND": "sqlite3", P+"PATH": str(path), P+"DIMENSION": "2"}
            # setup-python's shared builds need the loader path, but backend
            # selection must remain isolated from ambient config and secrets.
            env.update({key: os.environ[key] for key in ('LD_LIBRARY_PATH',)
                        if key in os.environ})
            run = lambda extra: subprocess.run([sys.executable, "-m", "palimpsest.backend_lifecycle", *extra], env=env, capture_output=True, text=True, timeout=30)
            absent = run([])
            self.assertEqual(absent.returncode, 1, absent.stderr + absent.stdout)
            self.assertNotIn(str(path), absent.stdout + absent.stderr)
            self.assertFalse(path.exists())
            store = native_vector_backend_from_environment(env)
            store.initialize()
            expected = identity({"content": "private", "namespace": "ns", "workspace": "ws", "vector_revision": "r"}, "model", 2)
            store.upsert("known", [1., 0.], expected)
            store.close()
            self.assertEqual(run([]).returncode, 0)
            candidates = Path(tmp) / "candidates.json"
            candidates.write_text(json.dumps([["known", expected]]))
            env.update({key.replace(P, "PALIMPSEST_DESTINATION_VECTOR_"): value for key, value in list(env.items())})
            before = path.read_bytes()
            result = run(["--candidates", str(candidates)])
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(json.loads(result.stdout)["counts"]["compatible"], 1)
            self.assertEqual(path.read_bytes(), before)

    def test_cli_loader_environment_is_narrow(self):
        import os
        import subprocess
        from unittest.mock import patch
        run = subprocess.run
        loader = os.environ.get('LD_LIBRARY_PATH', '')
        def checked_run(*args, **kwargs):
            env = kwargs['env']
            self.assertEqual(env.get('LD_LIBRARY_PATH'), loader)
            self.assertNotIn('PALIMPSEST_SYNTHETIC_SECRET', env)
            self.assertTrue(all(key == 'LD_LIBRARY_PATH' or
                                key.startswith(('PALIMPSEST_NATIVE_VECTOR_',
                                                'PALIMPSEST_DESTINATION_VECTOR_'))
                                for key in env))
            self.assertEqual(kwargs.get('timeout'), 30)
            return run(*args, **kwargs)
        with patch.dict(os.environ, {'LD_LIBRARY_PATH': loader,
                                     'PALIMPSEST_SYNTHETIC_SECRET': 'fixture-only'}):
            with patch('subprocess.run', side_effect=checked_run):
                self.test_cli_inspection_and_report_without_writes()
