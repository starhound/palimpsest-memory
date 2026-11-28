"""Malformed derived payloads must not materialize before bounded fallback."""

import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

OVERSIZE = 2 * 1024 * 1024
TABLES = {
    "native_bsc_projection": ("vector",),
    "native_bsa_projection": ("binding", "value_vector"),
    "native_bsq_projection": ("binding", "value_vector"),
}


@contextmanager
def materialization_probe():
    """Observe actual sqlite3 decoded rows, without changing their contents."""
    observed = []
    original = Store.read_connection

    @contextmanager
    def connection(store):
        with original(store) as db:
            factory = db.row_factory

            def capture(cursor, row):
                for value in row:
                    if isinstance(value, (bytes, str)):
                        observed.append(len(value))
                return factory(cursor, row) if factory else row

            db.row_factory = capture
            try:
                yield db
            finally:
                db.row_factory = factory

    with patch.object(Store, "read_connection", connection):
        yield observed


class ProjectionReadBoundsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        fact = remember_verified(
            self.store, "Cedar | step:1 | Review backup", "fixture"
        )
        self.fact_id = fact["id"]
        self.store.bsc_rebuild([self.fact_id])
        self.service = Service(self.store)

    def packets(self, target=None):
        if target is not None:
            return (
                target.search_hybrid("Cedar"),
                target.bsc_association_recall("Cedar", "step:1"),
                target.bsc_sequence_recall("Cedar"),
            )
        return tuple(
            self.service.dispatch(op, args)
            for op, args in (
                ("search_hybrid", {"query": "Cedar"}),
                ("bsc_association_recall", {"subject": "Cedar", "relation": "step:1"}),
                ("bsc_sequence_recall", {"episode": "Cedar"}),
            )
        )

    def test_public_service_never_materializes_oversized_projection_fields(self):
        expected = self.packets()
        for table, vectors in TABLES.items():
            digest = (
                "vector_sha256"
                if table == "native_bsc_projection"
                else "payload_sha256"
            )
            for column in ("identity", *vectors, digest):
                with self.subTest(table=table, column=column):
                    with self.assertRaisesRegex(RuntimeError, "rollback-fixture"):
                        with self.store.transaction() as db:
                            value = (
                                bytes(OVERSIZE) if column in vectors else "x" * OVERSIZE
                            )
                            db.execute(f"UPDATE {table} SET {column}=?", (value,))
                            with materialization_probe() as sizes:
                                actual = self.packets()
                            self.assertEqual(actual, expected)
                            self.assertLess(max(sizes, default=0), OVERSIZE)
                            raise RuntimeError("rollback-fixture")

    def test_wrong_sqlite_types_fall_back_with_complete_packets_and_no_writes(self):
        expected = self.packets()
        for table, vectors in TABLES.items():
            with self.subTest(table=table):
                with self.assertRaisesRegex(RuntimeError, "rollback-fixture"):
                    with self.store.transaction() as db:
                        db.execute(f"UPDATE {table} SET {vectors[0]}=?", ("x" * 1024,))
                        self.assertEqual(self.packets(), expected)
                        raise RuntimeError("rollback-fixture")
        self.assertEqual(self.packets(), expected)

    def test_nul_checksum_suffix_cannot_bypass_sql_read_bounds(self):
        expected = self.packets()
        for table in TABLES:
            digest = (
                "vector_sha256"
                if table == "native_bsc_projection"
                else "payload_sha256"
            )
            with self.subTest(table=table):
                with self.assertRaisesRegex(RuntimeError, "rollback-fixture"):
                    with self.store.transaction() as db:
                        value = "a" * 64 + "\x00" + "x" * OVERSIZE
                        self.assertEqual(
                            db.execute("SELECT length(?)", (value,)).fetchone()[0], 64
                        )
                        db.execute(f"UPDATE {table} SET {digest}=?", (value,))
                        with materialization_probe() as sizes:
                            actual = self.packets()
                        self.assertEqual(actual, expected)
                        self.assertLess(max(sizes, default=0), OVERSIZE)
                        raise RuntimeError("rollback-fixture")

    def test_authenticated_http_oversized_cache_falls_back_without_read_writes(self):
        server = serve(self.path, "127.0.0.1", 0, "synthetic-bounds-token")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            client = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                "synthetic-bounds-token",
                Identity("codex", "remote", "global"),
            )
            expected = self.packets(client)
            # Use real SQLite mutation only on this disposable synthetic cache.
            with closing(sqlite3.connect(self.path)) as db, db:
                for table, vectors in TABLES.items():
                    db.execute(f"UPDATE {table} SET {vectors[0]}=?", (bytes(OVERSIZE),))
            before = self.path.read_bytes()
            with materialization_probe() as sizes:
                actual = self.packets(client)
            self.assertEqual(actual, expected)
            self.assertTrue(all(p["results"] for p in actual))
            self.assertLess(max(sizes, default=0), OVERSIZE)
            self.assertEqual(self.path.read_bytes(), before)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_valid_projection_payloads_remain_used_after_read_only_restart(self):
        from palimpsest import (
            bsc_association_projection,
            bsc_projection,
            bsc_sequence_projection,
        )

        fresh = Store(self.path, initialize=False, read_only=True)
        candidates = fresh.search("Cedar", resolve=False)
        self.assertEqual(len(candidates), 1)
        before = self.path.read_bytes()
        for module in (
            bsc_projection,
            bsc_association_projection,
            bsc_sequence_projection,
        ):
            with self.subTest(module=module.__name__):
                with materialization_probe() as sizes:
                    result = module.lookup(fresh, candidates)
                self.assertEqual(len(result), 1)
                self.assertLessEqual(max(sizes), 1024)
        self.assertEqual(self.path.read_bytes(), before)
