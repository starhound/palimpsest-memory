"""Explicit known-key derived-vector projection between ready backends.

These tests use real disposable SQLite stores and the existing loopback HTTP
fixture from ``tests.test_native_search_backends``; no production systems are
touched. The projection is an explicit operator tool only: it is not a Store
backfill, not a migration, and not a retention proof. Selecting or inspecting
records never copies them.
"""
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from palimpsest.backend_lifecycle import ExplicitSQLiteBackend
from palimpsest.native_search_backends import create_native_vector_backend
from palimpsest.vector_identity import identity
from palimpsest.vector_store import SQLiteVectorStore

from tests import test_native_search_backends as fixture

VECTORS = {"alpha": [0.6, 0.8], "beta": [1.0, 0.0], "gamma": [0.8, 0.6]}
KEYS = {"alpha": "sentinel-key-alpha", "beta": "sentinel-key-beta",
        "gamma": "sentinel-key-gamma"}
MANIFEST_FIELDS = {"apply", "replace", "ok", "source_ready", "destination_ready",
                   "counts", "writes", "verified", "reasons"}
COUNT_FIELDS = ("copy_required", "copied", "replaced", "skipped_identical",
                "conflict", "source_missing", "source_mismatch", "source_changed",
                "unavailable", "failed", "not_attempted")


def _expected(key, revision="r1"):
    return identity({"content": "projection-content-" + key,
                     "namespace": "sentinel-namespace",
                     "workspace": "sentinel-workspace",
                     "vector_revision": revision},
                    "projection-model", 2)


def _sqlite_source(root, names):
    """Real disposable SQLite source holding the given known keys."""
    path = str(Path(root) / "source.sqlite3")
    writer = SQLiteVectorStore(path)
    for name in names:
        writer.upsert(KEYS[name], VECTORS[name], _expected(name))
    writer.close()
    return path


def _operator_destination(path, rows=()):
    """Operator-prepared destination index; index creation stays out of the tool."""
    writer = SQLiteVectorStore(path)
    for name, revision in rows:
        writer.upsert(KEYS[name], VECTORS[name], _expected(name, revision))
    writer.close()
    return path


class SpyBackend(ExplicitSQLiteBackend):
    """Real backend counting how often initialization happens."""

    def __init__(self, path, dimension):
        super().__init__(path, dimension)
        self.initialize_calls = 0

    def initialize(self):
        self.initialize_calls += 1
        super().initialize()


class ProjectionDryRunTests(unittest.TestCase):
    def test_default_dry_run_is_read_only_and_sanitized(self):
        import json
        from palimpsest.backend_projection import project_records
        with tempfile.TemporaryDirectory() as tmp:
            source_path = _sqlite_source(tmp, ["alpha", "beta", "gamma"])
            dest_path = str(Path(tmp) / "destination.sqlite3")
            _operator_destination(dest_path, rows=[("beta", "r1"), ("gamma", "r9")])
            source, destination = SpyBackend(source_path, 2), SpyBackend(dest_path, 2)
            source_bytes = Path(source_path).read_bytes()
            dest_bytes = Path(dest_path).read_bytes()
            records = [(KEYS[name], _expected(name)) for name in ("alpha", "beta", "gamma")]
            manifest = project_records(source, destination, records)
            self.assertEqual(set(manifest), MANIFEST_FIELDS)
            self.assertEqual(set(manifest["counts"]), set(COUNT_FIELDS))
            self.assertFalse(manifest["apply"])
            self.assertFalse(manifest["replace"])
            self.assertFalse(manifest["ok"])
            self.assertIn("conflict", manifest["reasons"])
            self.assertTrue(manifest["source_ready"])
            self.assertTrue(manifest["destination_ready"])
            self.assertEqual(manifest["counts"]["copy_required"], 1)
            self.assertEqual(manifest["counts"]["skipped_identical"], 1)
            self.assertEqual(manifest["counts"]["conflict"], 1)
            self.assertEqual(sum(manifest["counts"].values()), 3)
            self.assertEqual(manifest["writes"], 0)
            self.assertEqual(manifest["verified"], 0)
            self.assertEqual(source_bytes, Path(source_path).read_bytes())
            self.assertEqual(dest_bytes, Path(dest_path).read_bytes())
            self.assertEqual(source.initialize_calls, 0)
            self.assertEqual(destination.initialize_calls, 0)
            text = json.dumps(manifest)
            for secret in ("sentinel-key", "projection-content", "projection-model",
                           "content_sha256", source_path, dest_path,
                           "sentinel-namespace", "sentinel-workspace"):
                self.assertNotIn(secret, text)

    def test_dry_run_over_http_destination_never_writes(self):
        from palimpsest.backend_projection import project_records
        server = ThreadingHTTPServer(("127.0.0.1", 0), fixture.SearchNode)
        server.mode, server.api_key, server.vector_field = "normal", None, "vector"
        server.rows, server.calls, server.indexes, server.created = {}, [], {}, None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source_path = _sqlite_source(tmp, ["alpha"])
                destination = create_native_vector_backend(
                    "elasticsearch", "http://127.0.0.1:%d" % server.server_port,
                    "projection-index", 2)
                destination.initialize()  # operator creates the index out-of-band
                destination.upsert(KEYS["alpha"], VECTORS["alpha"],
                                   _expected("alpha", "r9"))
                server.calls = []
                source = ExplicitSQLiteBackend(source_path, 2)
                manifest = project_records(source, destination,
                                           [(KEYS["alpha"], _expected("alpha"))])
                self.assertFalse(manifest["ok"])
                self.assertEqual(manifest["counts"]["conflict"], 1)
                self.assertEqual(manifest["writes"], 0)
                self.assertTrue(all(call[0] == "GET" for call in server.calls))
                self.assertGreaterEqual(len(server.calls), 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


class ProjectionApplyTests(unittest.TestCase):
    def test_explicit_apply_copies_into_ready_destination_without_creating_index(self):
        import sqlite3
        from palimpsest.backend_projection import project_records
        with tempfile.TemporaryDirectory() as tmp:
            source_path = _sqlite_source(tmp, ["alpha"])
            dest_path = str(Path(tmp) / "destination.sqlite3")
            _operator_destination(dest_path, rows=[("beta", "r7")])
            source = ExplicitSQLiteBackend(source_path, 2)
            destination = SpyBackend(dest_path, 2)
            destination.initialize()  # the operator opens the writer out-of-band
            self.addCleanup(destination.close)
            db = sqlite3.connect(dest_path)
            tables_before = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            db.close()
            manifest = project_records(source, destination,
                                       [(KEYS["alpha"], _expected("alpha"))], apply=True)
            self.assertTrue(manifest["apply"])
            self.assertTrue(manifest["ok"])
            self.assertEqual(manifest["reasons"], [])
            self.assertEqual(manifest["counts"]["copied"], 1)
            self.assertEqual(manifest["writes"], 1)
            self.assertEqual(manifest["verified"], 1)
            self.assertEqual(destination.initialize_calls, 1)  # operator's only
            db = sqlite3.connect(dest_path)
            tables_after = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            db.close()
            self.assertEqual(tables_before, tables_after)  # no schema journal
            reader = ExplicitSQLiteBackend(dest_path, 2)
            try:
                vector, metadata = reader.get(KEYS["alpha"])
                self.assertEqual(vector, VECTORS["alpha"])  # exact stored vector
                self.assertEqual(metadata, _expected("alpha"))  # exact identity
                self.assertIsNotNone(reader.get(KEYS["beta"]))  # unrelated row kept
            finally:
                reader.close()

    def test_apply_refuses_missing_destination_without_creating_it(self):
        from palimpsest.backend_projection import project_records
        with tempfile.TemporaryDirectory() as tmp:
            source_path = _sqlite_source(tmp, ["alpha"])
            dest_path = str(Path(tmp) / "absent-destination.sqlite3")
            source = ExplicitSQLiteBackend(source_path, 2)
            destination = SpyBackend(dest_path, 2)
            manifest = project_records(source, destination,
                                       [(KEYS["alpha"], _expected("alpha"))], apply=True)
            self.assertFalse(manifest["ok"])
            self.assertIn("destination_not_ready", manifest["reasons"])
            self.assertEqual(manifest["counts"]["unavailable"], 1)
            self.assertEqual(manifest["writes"], 0)
            self.assertEqual(destination.initialize_calls, 0)
            self.assertFalse(Path(dest_path).exists())
            dry = project_records(source, destination,
                                  [(KEYS["alpha"], _expected("alpha"))])
            self.assertFalse(dry["ok"])
            self.assertEqual(destination.initialize_calls, 0)
            self.assertFalse(Path(dest_path).exists())

    def test_apply_never_auto_initializes_the_destination_writer(self):
        from palimpsest.backend_projection import project_records
        with tempfile.TemporaryDirectory() as tmp:
            source_path = _sqlite_source(tmp, ["alpha"])
            dest_path = str(Path(tmp) / "destination.sqlite3")
            _operator_destination(dest_path)  # index exists; no writer opened
            source = ExplicitSQLiteBackend(source_path, 2)
            destination = SpyBackend(dest_path, 2)
            dest_bytes = Path(dest_path).read_bytes()
            manifest = project_records(source, destination,
                                       [(KEYS["alpha"], _expected("alpha"))], apply=True)
            self.assertFalse(manifest["ok"])
            self.assertIn("write_failure", manifest["reasons"])
            self.assertEqual(manifest["counts"]["failed"], 1)
            self.assertEqual(manifest["counts"]["not_attempted"], 0)
            self.assertEqual(manifest["writes"], 1)  # one attempt, never retried
            self.assertEqual(destination.initialize_calls, 0)  # never auto-initialized
            self.assertEqual(dest_bytes, Path(dest_path).read_bytes())

    def test_apply_to_missing_http_index_sends_no_writes(self):
        from palimpsest.backend_projection import project_records
        server = ThreadingHTTPServer(("127.0.0.1", 0), fixture.SearchNode)
        server.mode, server.api_key, server.vector_field = "normal", None, "vector"
        server.rows, server.calls, server.indexes, server.created = {}, [], {}, None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source_path = _sqlite_source(tmp, ["alpha"])
                destination = create_native_vector_backend(
                    "elasticsearch", "http://127.0.0.1:%d" % server.server_port,
                    "projection-index", 2)  # index deliberately never created
                source = ExplicitSQLiteBackend(source_path, 2)
                manifest = project_records(source, destination,
                                           [(KEYS["alpha"], _expected("alpha"))],
                                           apply=True)
                self.assertFalse(manifest["ok"])
                self.assertIn("destination_not_ready", manifest["reasons"])
                self.assertEqual(manifest["writes"], 0)
                self.assertTrue(all(call[0] == "GET" for call in server.calls))
                self.assertEqual(server.created, None)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)



class ProjectionVerificationTests(unittest.TestCase):
    def pair(self):
        from unittest.mock import Mock
        from copy import deepcopy
        meta=_expected('alpha');record=(VECTORS['alpha'],meta)
        source,destination=Mock(),Mock()
        for store in (source,destination):store.inspect.return_value={'ready':True,'dimension':2}
        source.get.side_effect=lambda key:deepcopy(record)
        destination.get.return_value=None
        return source,destination,[(KEYS['alpha'],meta)],record

    def test_identical_records_skip_but_nonunit_corruption_is_conflict(self):
        from palimpsest.backend_projection import project_records
        s,d,records,record=self.pair();d.get.return_value=record
        report=project_records(s,d,records,apply=True)
        self.assertEqual(report['counts']['skipped_identical'],1);d.upsert.assert_not_called()
        d.get.return_value=([1.2,1.6],record[1])
        report=project_records(s,d,records,apply=True)
        self.assertFalse(report['ok']);self.assertEqual(report['counts']['conflict'],1);d.upsert.assert_not_called()

    def test_conflict_requires_explicit_replace_and_verified_readback(self):
        from palimpsest.backend_projection import project_records
        s,d,records,record=self.pair();occupied=([1.,0.],record[1])
        d.get.return_value=occupied
        report=project_records(s,d,records,apply=True)
        self.assertFalse(report['ok']);d.upsert.assert_not_called()
        d.get.side_effect=[occupied,record]
        report=project_records(s,d,records,apply=True,replace=True)
        self.assertTrue(report['ok']);self.assertEqual(report['counts']['replaced'],1);self.assertEqual(report['verified'],1)

    def test_unknown_write_stops_then_resume_checks_actual_destination(self):
        from palimpsest.backend_projection import project_records
        s,d,records,record=self.pair();records.append((KEYS['beta'],_expected('beta')))
        d.upsert.side_effect=RuntimeError('secret-endpoint')
        report=project_records(s,d,records,apply=True)
        self.assertFalse(report['ok']);self.assertEqual(report['writes'],1)
        self.assertEqual(report['verified'],0);self.assertEqual(report['counts']['not_attempted'],1)
        self.assertNotIn('secret',str(report));d.upsert.assert_called_once()
        d.upsert.reset_mock();d.upsert.side_effect=None;d.get.return_value=record
        resumed=project_records(s,d,records[:1],apply=True)
        self.assertTrue(resumed['ok']);self.assertEqual(resumed['counts']['skipped_identical'],1);d.upsert.assert_not_called()

    def test_write_must_verify_destination_and_cannot_claim_success_on_missing(self):
        from palimpsest.backend_projection import project_records
        for bad in (None,([1.,0.],_expected('alpha')),([1.2,1.6],_expected('alpha'))):
            with self.subTest(bad=bad):
                s,d,records,record=self.pair();d.get.side_effect=[None,bad]
                report=project_records(s,d,records,apply=True)
                self.assertFalse(report['ok']);self.assertEqual(report['verified'],0);self.assertEqual(report['counts']['copied'],0)

    def test_source_recheck_before_and_after_copy_detects_mutation(self):
        from palimpsest.backend_projection import project_records
        for when in ('before','after'):
            s,d,records,record=self.pair();changed=(VECTORS['alpha'],_expected('alpha','changed'))
            s.get.side_effect=[record,changed] if when=='before' else [record,record,changed]
            d.get.side_effect=[None,record]
            report=project_records(s,d,records,apply=True)
            self.assertFalse(report['ok']);self.assertEqual(report['verified'],0);self.assertEqual(report['counts']['source_changed'],1)
            if when=='before':d.upsert.assert_not_called()
            s.upsert.assert_not_called();s.delete.assert_not_called()

    def test_deadline_and_flags_validated_and_checked_between_calls(self):
        from palimpsest.backend_projection import project_records
        s,d,records,record=self.pair()
        for kwargs in ({'apply':'yes'},{'replace':1},{'deadline':True},{'deadline':301}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):project_records(s,d,records,**kwargs)
        s.inspect.assert_not_called()
        clock=[0.]
        def slow():clock[0]=2.;return {'ready':True,'dimension':2}
        s.inspect.side_effect=slow
        report=project_records(s,d,records,apply=True,deadline=1,monotonic=lambda:clock[0])
        self.assertFalse(report['ok']);d.inspect.assert_not_called();s.get.assert_not_called()
        self.assertIn('deadline_exceeded',report['reasons'])
        s.inspect.side_effect=None;clock[0]=0.
        def slow_read(key):clock[0]=2.;return record
        s.get.side_effect=slow_read
        report=project_records(s,d,records,apply=True,deadline=1,monotonic=lambda:clock[0])
        self.assertFalse(report['ok']);d.get.assert_not_called();d.upsert.assert_not_called()

    def test_manifest_admission_and_source_missing_are_not_success(self):
        from palimpsest.backend_projection import project_records
        s,d,records,record=self.pair()
        for bad in ([(KEYS['alpha'],{})],records*1001,[('bad\ud800',record[1])]):
            with self.assertRaises(ValueError):project_records(s,d,bad)
        s.inspect.assert_not_called();s.get.return_value=None;s.get.side_effect=None
        self.assertFalse(project_records(s,d,records)['ok'])


class ProjectionCLITests(unittest.TestCase):
    def test_existing_writer_refuses_missing_or_wrong_schema_without_creating(self):
        from palimpsest.vector_store import SQLiteVectorStore
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'absent.db'
            with self.assertRaises(Exception):SQLiteVectorStore(str(path),existing_only=True)
            self.assertFalse(path.exists())
            import sqlite3
            db=sqlite3.connect(path);db.execute('CREATE TABLE unrelated(x)');db.commit();db.close()
            before=path.read_bytes()
            with self.assertRaises(Exception):SQLiteVectorStore(str(path),existing_only=True)
            self.assertEqual(before,path.read_bytes())
            ready=_operator_destination(str(Path(root)/'ready.db'))
            store=SQLiteVectorStore(ready,existing_only=True)
            try:
                store.upsert('known',[1.,0.])
                self.assertEqual(store.get('known'),([1.,0.],{}))
            finally:store.close()

    def test_cli_dryrun_apply_and_restart_are_real_and_no_index_creation(self):
        import os,json,subprocess,sys
        with tempfile.TemporaryDirectory() as root:
            source_path=_sqlite_source(root,['alpha'])
            dest_path=_operator_destination(str(Path(root)/'destination.db'))
            manifest=Path(root)/'known.json';manifest.write_text(json.dumps([[KEYS['alpha'],_expected('alpha')]]))
            env={k:v for k,v in os.environ.items() if not k.startswith(('PALIMPSEST_NATIVE_VECTOR_','PALIMPSEST_DESTINATION_VECTOR_'))}
            for prefix,path in [('PALIMPSEST_NATIVE_VECTOR_',source_path),('PALIMPSEST_DESTINATION_VECTOR_',dest_path)]:
                env.update({prefix+'BACKEND':'sqlite3',prefix+'PATH':path,prefix+'DIMENSION':'2'})
            cmd=[sys.executable,'-m','palimpsest.backend_projection','--records',str(manifest)]
            before=(Path(source_path).read_bytes(),Path(dest_path).read_bytes())
            dry=subprocess.run(cmd,env=env,capture_output=True,text=True)
            self.assertEqual(dry.returncode,0,dry.stderr);self.assertEqual(json.loads(dry.stdout)['counts']['copy_required'],1)
            self.assertEqual(before,(Path(source_path).read_bytes(),Path(dest_path).read_bytes()))
            applied=subprocess.run(cmd+['--apply','--deadline','2'],env=env,capture_output=True,text=True)
            self.assertEqual(applied.returncode,0,applied.stderr+applied.stdout);self.assertEqual(json.loads(applied.stdout)['verified'],1)
            repeated=subprocess.run(cmd+['--apply'],env=env,capture_output=True,text=True)
            self.assertEqual(json.loads(repeated.stdout)['counts']['skipped_identical'],1)
            self.assertEqual(json.loads(repeated.stdout)['writes'],0)
            self.assertEqual(before[0],Path(source_path).read_bytes())
            env['PALIMPSEST_DESTINATION_VECTOR_PATH']=str(Path(root)/'missing.db')
            missing=subprocess.run(cmd+['--apply'],env=env,capture_output=True,text=True)
            self.assertEqual(missing.returncode,1);self.assertFalse(Path(env['PALIMPSEST_DESTINATION_VECTOR_PATH']).exists())
            self.assertNotIn(root,missing.stdout+missing.stderr)
            manifest.write_bytes(b'['*(1024*1024+1))
            bad=subprocess.run(cmd,env=env,capture_output=True,text=True)
            self.assertEqual(bad.returncode,2);self.assertNotIn(root,bad.stdout+bad.stderr)

if __name__ == "__main__":
    unittest.main()
