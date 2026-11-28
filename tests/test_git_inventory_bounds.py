"""Tracked inventory limits are enforced before exclusion and index publication."""

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from tests import test_ingestion_snapshot_safety


class GitInventoryBoundsTests(unittest.TestCase):
    def test_actual_authenticated_http_refusal_then_explicit_success(self):
        import json
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from adapters.global_http import serve

        server = serve(
            Path(self.tmp.name) / "http.db", "127.0.0.1", 0, "inventory-fixture-token"
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        service = server.RequestHandlerClass.service
        CodeIndex(service.store)
        url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"

        def call(operation, args, authenticated=True):
            headers = {"Content-Type": "application/json"}
            if authenticated:
                headers["Authorization"] = "Bearer inventory-fixture-token"
            request = Request(
                url,
                data=json.dumps({"operation": operation, "args": args}).encode(),
                headers=headers,
            )
            with urlopen(request, timeout=5) as response:
                return json.loads(response.read())["result"]

        args = {"path": str(self.repo)}
        with self.assertRaises(HTTPError) as refused:
            call("code_index_repository", args, False)
        self.assertEqual(refused.exception.code, 401)
        refused.exception.close()
        with patch.object(CodeIndex, "MAX_TRACKED_BYTES", 3):
            with self.assertRaises(HTTPError) as refused:
                call("code_index_repository", args)
        self.assertEqual(refused.exception.code, 400)
        refused.exception.close()
        with service.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM code_repositories").fetchone()[0], 0
            )
        self.assertEqual(call("code_index_repository", args)["files_indexed"], 1)
        result = call(
            "code_task_context", {"repository": str(self.repo), "task": "original"}
        )
        self.assertTrue(result["evidence"])

    setUp = test_ingestion_snapshot_safety.IngestionSnapshotSafetyTests.setUp
    git = test_ingestion_snapshot_safety.IngestionSnapshotSafetyTests.git
    commit = test_ingestion_snapshot_safety.IngestionSnapshotSafetyTests.commit
    snapshot = test_ingestion_snapshot_safety.IngestionSnapshotSafetyTests.snapshot

    def test_raw_path_cap_refuses_incremental_service_refresh_before_exclusions(self):
        first = Service(self.store).dispatch(
            "code_index_repository", {"path": str(self.repo)}
        )
        self.assertEqual(first["files_indexed"], 1)
        self.assertTrue(self.index.symbol("original"))
        before = self.snapshot()
        excluded = self.repo / "node_modules"
        excluded.mkdir()
        for name in ("one.txt", "two.txt", "three.txt"):
            (excluded / name).write_text("excluded fixture")
        self.git("add", ".")
        spawned = []
        real_popen = subprocess.Popen

        def observe(argv, *args, **kwargs):
            child = real_popen(argv, *args, **kwargs)
            if "ls-files" in argv:
                spawned.append(child)
            return child

        with (
            patch("subprocess.Popen", observe),
            patch.object(CodeIndex, "MAX_TRACKED_PATHS", 2, create=True),
        ):
            with self.assertRaisesRegex(
                ValueError, "git inventory path limit exceeded"
            ):
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(
            spawned[0].returncode, "Git must be reaped before refusal returns"
        )
        self.assertTrue(spawned[0].stdout.closed)

    def test_raw_byte_cap_refuses_first_registration_without_partial_rows(self):
        before = self.snapshot()
        with patch.object(CodeIndex, "MAX_TRACKED_BYTES", 3, create=True):
            with self.assertRaisesRegex(
                ValueError, "git inventory byte limit exceeded"
            ):
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertEqual(self.snapshot(), before)

    def test_enumeration_deadline_kills_and_reaps_a_silent_producer(self):
        import sys
        import time

        before = self.snapshot()
        spawned = []
        real_popen = subprocess.Popen

        def slow_inventory(argv, *args, **kwargs):
            if "ls-files" in argv:
                # Real bounded-lived subprocess, not a fabricated successful Git response.
                child = real_popen(
                    [sys.executable, "-c", "import time;time.sleep(0.5)"],
                    *args,
                    **kwargs,
                )
                spawned.append(child)
                return child
            return real_popen(argv, *args, **kwargs)

        started = time.monotonic()
        with (
            patch("subprocess.Popen", slow_inventory),
            patch.object(CodeIndex, "TRACKED_TIMEOUT", 0.1, create=True),
        ):
            with self.assertRaisesRegex(ValueError, "git inventory deadline exceeded"):
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].returncode)
        self.assertTrue(spawned[0].stdout.closed)

    def test_exact_limits_preserve_nul_filenames_and_real_symbol_lookup(self):
        names = ["line\nbreak.py", "tab\tname.py", "café name.py"]
        for i, name in enumerate(names):
            (self.repo / name).write_text(f"def unusual_{i}():\n    return {i}\n")
        self.git("add", ".")
        expected = sorted(["app.py", *names])
        byte_count = sum(len(name.encode("utf-8")) + 1 for name in expected)
        real_output = subprocess.check_output
        real_read = __import__("os").read
        real_popen = subprocess.Popen
        read_sizes, inventories = [], []

        def observe_inventory(argv, *args, **kwargs):
            child = real_popen(argv, *args, **kwargs)
            if "ls-files" in argv:
                inventories.append(child)
            return child

        def no_unbounded_inventory(argv, *args, **kwargs):
            self.assertNotIn(
                "ls-files", argv, "inventory must not use allocating check_output"
            )
            return real_output(argv, *args, **kwargs)

        def observed_read(fd, size):
            if any(
                not child.stdout.closed and fd == child.stdout.fileno()
                for child in inventories
            ):
                read_sizes.append(size)
            return real_read(fd, size)

        with (
            patch.object(CodeIndex, "MAX_TRACKED_PATHS", len(expected)),
            patch.object(CodeIndex, "MAX_TRACKED_BYTES", byte_count),
            patch("subprocess.check_output", no_unbounded_inventory),
            patch("subprocess.Popen", observe_inventory),
            patch("os.read", observed_read),
        ):
            self.assertEqual(self.index._tracked(str(self.repo)), expected)
            out = Service(self.store).dispatch(
                "code_index_repository", {"path": str(self.repo)}
            )
        self.assertEqual(out["files_indexed"], 4)
        self.assertTrue(read_sizes)
        self.assertTrue(all(0 < n <= byte_count + 1 for n in read_sizes))
        for i in range(3):
            self.assertTrue(self.index.symbol(f"unusual_{i}"))

    def test_deadline_also_bounds_wait_after_producer_closes_stdout(self):
        import sys

        spawned = []
        real_popen = subprocess.Popen

        def stalled_exit(argv, *args, **kwargs):
            if "ls-files" in argv:
                child = real_popen(
                    [
                        sys.executable,
                        "-c",
                        "import os,time;os.close(1);time.sleep(0.5)",
                    ],
                    *args,
                    **kwargs,
                )
                spawned.append(child)
                return child
            return real_popen(argv, *args, **kwargs)

        before = self.snapshot()
        with (
            patch("subprocess.Popen", stalled_exit),
            patch.object(CodeIndex, "TRACKED_TIMEOUT", 0.1),
        ):
            with self.assertRaisesRegex(ValueError, "git inventory deadline exceeded"):
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(spawned[0].returncode)
        self.assertTrue(spawned[0].stdout.closed)

    def test_large_actual_git_inventory_stops_before_any_source_read(self):
        for i in range(512):
            (self.repo / f"item-{i:04}.py").write_text("# fixture\n")
        self.git("add", ".")
        before = self.snapshot()
        with (
            patch.object(CodeIndex, "MAX_TRACKED_PATHS", 128),
            patch.object(
                self.index, "_read_source", wraps=self.index._read_source
            ) as reads,
        ):
            with self.assertRaisesRegex(
                ValueError, "git inventory path limit exceeded"
            ):
                self.index.index_repository(str(self.repo))
        self.assertEqual(reads.call_count, 0)
        self.assertEqual(self.snapshot(), before)

    def test_oversize_pipe_producer_is_reaped_and_reads_only_detection_byte(self):
        import os
        import sys

        real_popen, real_read = subprocess.Popen, os.read
        spawned, sizes = [], []

        def oversized(argv, *args, **kwargs):
            if "ls-files" in argv:
                child = real_popen(
                    [
                        sys.executable,
                        "-c",
                        'import os,time;os.write(1,b"x"*1000000);time.sleep(0.5)',
                    ],
                    *args,
                    **kwargs,
                )
                spawned.append(child)
                return child
            return real_popen(argv, *args, **kwargs)

        def observe_read(fd, size):
            if spawned and fd == spawned[-1].stdout.fileno():
                sizes.append(size)
            return real_read(fd, size)

        before = self.snapshot()
        with (
            patch.object(CodeIndex, "MAX_TRACKED_BYTES", 32),
            patch("subprocess.Popen", oversized),
            patch("os.read", observe_read),
        ):
            with self.assertRaisesRegex(
                ValueError, "git inventory byte limit exceeded"
            ):
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(sizes)
        self.assertTrue(all(0 < size <= 33 for size in sizes), sizes)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].returncode)
        self.assertTrue(spawned[0].stdout.closed)
