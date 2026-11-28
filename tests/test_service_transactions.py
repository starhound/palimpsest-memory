"""Exercise retries at the public boundary, including real process death."""
import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from adapters.global_http import serve
from contracts.operations import IdempotencyConflict
from palimpsest.service import Service
from palimpsest.store import Store


class ServiceTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "memory.db"
        self.store = Store(self.path, namespace="test", workspace="test")
        self.service = Service(self.store)

    def test_concurrent_service_retries_create_one_mutation(self):
        barrier = threading.Barrier(8)

        def call(_):
            barrier.wait(timeout=10)
            return self.service.dispatch("prospective_add", {
                "content": "follow up", "request_id": "same",
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(call, range(8)))
        self.assertEqual(len({row["id"] for row in results}), 1)
        self.assertEqual(len(self.service.improvements.prospective_list()), 1)

    def test_replay_record_failure_rolls_back_mutation(self):
        with self.store._connection(write=True) as db:
            db.execute("""CREATE TRIGGER reject_request BEFORE INSERT ON requests
                          BEGIN SELECT RAISE(ABORT, 'simulated replay failure'); END""")
        with self.assertRaisesRegex(Exception, "simulated replay failure"):
            self.service.dispatch("workflow_create", {
                "name": "once", "steps": ["review"], "request_id": "rollback",
            })
        self.assertEqual(self.service.improvements.workflow_list(), [])
        with self.store._connection(write=True) as db:
            db.execute("DROP TRIGGER reject_request")
        self.service.dispatch("workflow_create", {
            "name": "once", "steps": ["review"], "request_id": "rollback",
        })
        self.assertEqual(len(self.service.improvements.workflow_list()), 1)

    def test_changed_payload_rejected_before_second_mutation(self):
        self.service.dispatch("prospective_add", {"content": "first", "request_id": "key"})
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch("prospective_add", {"content": "second", "request_id": "key"})
        self.assertEqual(len(self.service.improvements.prospective_list()), 1)

    def test_process_death_before_commit_and_after_commit(self):
        # session_open initializes schema with executescript; it must not commit
        # the outer transaction. os._exit bypasses Python rollback/finalizers.
        script = """
import os, sys
from palimpsest.store import Store
from palimpsest.service import Service
s = Service(Store(sys.argv[1], namespace='test', workspace='test'))
original = s._dispatch
def dying(operation, args, principal=None):
    result = original(operation, args, principal=principal)
    if sys.argv[2] == 'before': os._exit(73)
    return result
s._dispatch = dying
s.dispatch('session_open', {'session_id': 'crash-session', 'request_id': 'crash'})
os._exit(74)
"""
        for phase, code, count in (("before", 73, 0), ("after", 74, 1)):
            with self.subTest(phase=phase):
                result = subprocess.run([sys.executable, "-c", script, str(self.path), phase],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, code, result.stderr)
                with self.store._connection() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], count)
                    self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE request_id='crash'").fetchone()[0], count)
        first = self.service.dispatch("session_open", {"session_id": "crash-session", "request_id": "crash"})
        self.assertEqual(first, self.service.dispatch("session_open", {
            "session_id": "crash-session", "request_id": "crash",
        }))

    def test_nested_savepoint_and_schema_script_do_not_commit_outer_write(self):
        with self.assertRaisesRegex(RuntimeError, "abort outer"):
            with self.store.transaction() as db:
                db.executescript("CREATE TABLE rollback_probe (value TEXT); INSERT INTO rollback_probe VALUES ('a;b');")
                try:
                    with self.store._connection(write=True) as nested:
                        nested.execute("INSERT INTO rollback_probe VALUES ('nested')")
                        raise ValueError("abort inner")
                except ValueError:
                    pass
                self.assertEqual(db.execute("SELECT value FROM rollback_probe").fetchall()[0][0], "a;b")
                self.assertEqual(db.execute("SELECT count(*) FROM rollback_probe").fetchone()[0], 1)
                raise RuntimeError("abort outer")
        with self.store._connection() as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='rollback_probe'").fetchone())

    def test_concurrent_authenticated_http_retries_create_one_mutation(self):
        contenders = 6
        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "test"}):
            # This tests admitted idempotent concurrency, not overload. Explicitly
            # admit the full cohort; production's four-write default stays bounded.
            server = serve(self.path, "127.0.0.1", 0, "fixture-token",
                           workspace="test", max_write_workers=contenders)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/dispatch"
        barrier = threading.Barrier(contenders)
        admitted = threading.Barrier(contenders)
        dispatch = server.RequestHandlerClass.service.dispatch

        def concurrent_dispatch(operation, args, **kwargs):
            # All six must own a mutation slot together before any reaches the
            # real transaction/idempotency code. No serial retry can satisfy this.
            admitted.wait(timeout=10)
            return dispatch(operation, args, **kwargs)

        def call(_):
            barrier.wait(timeout=10)
            request = Request(endpoint, data=json.dumps({
                "operation": "prospective_add",
                "args": {"content": "http follow up", "request_id": "http-same"},
            }).encode(), headers={"Authorization": "Bearer fixture-token", "Content-Type": "application/json"})
            try:
                with urlopen(request, timeout=20) as response:
                    return json.load(response)["result"]
            except HTTPError as error:
                error.close()
                raise

        with patch.object(server.RequestHandlerClass.service, "dispatch",
                          side_effect=concurrent_dispatch):
            with concurrent.futures.ThreadPoolExecutor(max_workers=contenders) as pool:
                results = list(pool.map(call, range(contenders)))
        self.assertEqual(len(results), contenders)
        self.assertTrue(all(row == results[0] for row in results))
        self.assertEqual(len({row["id"] for row in results}), 1)
        self.assertEqual(len(self.service.improvements.prospective_list()), 1)
        with self.store._connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM requests WHERE request_id='http-same'"
            ).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
