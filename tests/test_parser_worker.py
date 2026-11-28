"""Optional grammar parsing is isolated by a bounded scope-owned process."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import parser_worker
from palimpsest.code_index import OptionalParserRefusal
from palimpsest.parsers import extract_tree_with_outcome
from palimpsest.service import Service


class ParserWorkerTests(unittest.TestCase):
    def test_worker_environment_excludes_credentials_and_pythonpath(self):
        with patch.dict(
            os.environ,
            {
                "LD_LIBRARY_PATH": "/runtime/lib",
                "DYLD_FALLBACK_LIBRARY_PATH": "/fallback",
                "PYTHONPATH": "/untrusted/module/path",
                "GITHUB_TOKEN": "must-not-cross",
                "PALIMPSEST_API_TOKEN": "must-not-cross",
            },
            clear=True,
        ):
            env = parser_worker._worker_environment(10, 123)
        self.assertEqual(env["LD_LIBRARY_PATH"], "/runtime/lib")
        self.assertEqual(env["DYLD_FALLBACK_LIBRARY_PATH"], "/fallback")
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("PALIMPSEST_API_TOKEN", env)
        self.assertNotIn("PATH", env)

    @unittest.skipUnless(
        parser_worker._resource_limits_available(),
        "POSIX parser worker resource limits are unavailable",
    )
    def test_input_and_output_frames_refuse_without_unbounded_allocation(self):
        with patch.object(
            parser_worker.ParserWorkerSession,
            "_start",
            side_effect=AssertionError("oversized input must not start a worker"),
        ):
            _symbols, _edges, status = parser_worker.extract_tree_bounded(
                "x" * (parser_worker.MAX_INPUT_BYTES + 1),
                "large.js",
                "javascript",
            )
        self.assertEqual(status, "parser_resource_limit")

        session = parser_worker.ParserWorkerSession(
            deadline=time.monotonic() + 2,
            worker_script="import os; os.write(1,b'x'*3000000)",
        )
        spawned = []
        original_start = session._start

        def capture_start():
            result = original_start()
            if session.process is not None:
                spawned.append(session.process)
            return result

        with patch.object(session, "_start", side_effect=capture_start):
            result = session.parse(b"x", "a.js", "javascript")
        self.assertEqual(result["status"], "parser_resource_limit")
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())

    @unittest.skipUnless(
        parser_worker._resource_limits_available(),
        "POSIX parser worker resource limits are unavailable",
    )
    def test_supported_grammars_and_parser_outcomes(self):
        examples = {
            "javascript": ("module.js", "export function add(a,b){return a+b;}"),
            "typescript": (
                "module.ts",
                "export function add(a:number,b:number):number{return a+b;}",
            ),
            "go": ("module.go", "package demo\nfunc Add(a int) int { return a }"),
            "rust": ("module.rs", "pub fn add(a: i32) -> i32 { a }"),
            "java": ("Module.java", "class Module { int add(int a) { return a; } }"),
        }
        for language, (path, source) in examples.items():
            with self.subTest(language=language):
                symbols, _edges, status = extract_tree_with_outcome(
                    source, path, language
                )
                package = {
                    "javascript": "tree_sitter_javascript",
                    "typescript": "tree_sitter_typescript",
                    "go": "tree_sitter_go",
                    "rust": "tree_sitter_rust",
                    "java": "tree_sitter_java",
                }[language]
                if importlib.util.find_spec("tree_sitter") and importlib.util.find_spec(
                    package
                ):
                    self.assertEqual(status, "declarations")
                    self.assertTrue(symbols)
                else:
                    self.assertEqual(status, "parser_unavailable")

        self.assertEqual(
            extract_tree_with_outcome("", "empty.js", "javascript")[2],
            "no_declarations",
        )
        self.assertEqual(
            extract_tree_with_outcome("function broken( {", "bad.js", "javascript")[2],
            "syntax_error",
        )

    @unittest.skipUnless(
        importlib.util.find_spec("tree_sitter_javascript")
        and parser_worker._resource_limits_available(),
        "JavaScript grammar or process resource limits are unavailable",
    )
    def test_deep_nested_syntax_refuses_without_partial_parser_output(self):
        source = "function nested(){return " + "(" * 1800 + "1" + ")" * 1800 + ";}"
        symbols, edges, status = extract_tree_with_outcome(
            source, "deep.js", "javascript"
        )
        self.assertEqual(status, "parser_resource_limit")
        self.assertEqual(symbols, [])
        self.assertEqual(edges, [])

    @unittest.skipUnless(
        parser_worker._resource_limits_available(),
        "POSIX parser worker resource limits are unavailable",
    )
    def test_worker_crash_is_a_fixed_refusal_and_reaped(self):
        session = parser_worker.ParserWorkerSession(
            deadline=time.monotonic() + 2,
            worker_script="import os; os.abort()",
        )
        spawned = []
        original_start = session._start

        def capture_start():
            result = original_start()
            if session.process is not None:
                spawned.append(session.process)
            return result

        with patch.object(session, "_start", side_effect=capture_start):
            result = session.parse(b"x", "a.js", "javascript")
        self.assertEqual(result["status"], "parser_failed")
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        self.assertIsNone(session.process)

    @unittest.skipUnless(
        parser_worker._resource_limits_available(),
        "POSIX parser worker resource limits are unavailable",
    )
    def test_deep_or_malformed_protocol_responses_are_refused_and_reaped(self):
        payloads = {
            "deep": (
                b'{"status":"declarations","symbols":'
                + b"[" * 1500
                + b"]" * 1500
                + b',"edges":[]}'
            ),
            "bad_symbol_shape": (
                b'{"status":"declarations","symbols":[{}],"edges":[]}'
            ),
        }
        for case, payload in payloads.items():
            with self.subTest(case=case):
                script = (
                    "import os,struct,time; "
                    f"payload={payload!r}; "
                    "os.write(1,struct.pack('>I',len(payload))+payload); "
                    "time.sleep(60)"
                )
                session = parser_worker.ParserWorkerSession(
                    deadline=time.monotonic() + 2,
                    worker_script=script,
                )
                spawned = []
                original_start = session._start

                def capture_start():
                    result = original_start()
                    if session.process is not None:
                        spawned.append(session.process)
                    return result

                with patch.object(session, "_start", side_effect=capture_start):
                    result = session.parse(b"x", "a.js", "javascript")
                self.assertEqual(result["status"], "parser_failed")
                self.assertEqual(len(spawned), 1)
                self.assertIsNotNone(spawned[0].poll())

    def test_inherited_cpu_hard_limit_caps_worker_startup_budget(self):
        if not parser_worker._resource_limits_available():
            self.skipTest("POSIX parser worker resource limits are unavailable")
        with patch.object(parser_worker, "_inherited_cpu_hard_limit", return_value=5):
            session = parser_worker.ParserWorkerSession(
                deadline=time.monotonic() + 60,
                worker_script=(
                    "import os,struct; "
                    'payload=b\'{"status":"no_declarations","symbols":[],"edges":[]}\'; '
                    "os.write(1,struct.pack('>I',len(payload))+payload)"
                ),
            )
            spawned = []
            environments = []
            original_start = session._start
            original_environment = parser_worker._worker_environment

            def capture_environment(cpu_limit, parent_pid):
                env = original_environment(cpu_limit, parent_pid)
                environments.append(env)
                return env

            def capture_start():
                result = original_start()
                if session.process is not None:
                    spawned.append(session.process)
                return result

            with (
                patch.object(session, "_start", side_effect=capture_start),
                patch.object(
                    parser_worker,
                    "_worker_environment",
                    side_effect=capture_environment,
                ),
            ):
                result = session.parse(b"x", "a.js", "javascript")
            session.close()
            self.assertEqual(result["status"], "no_declarations")
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(spawned[0].poll())
            self.assertEqual(environments[0]["PALIMPSEST_PARSER_CPU_LIMIT"], "5")

    @unittest.skipUnless(
        parser_worker._resource_limits_available() and Path("/proc").is_dir(),
        "Linux process groups and resource limits are required",
    )
    def test_wall_refusal_kills_and_reaps_worker_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            child_pid_file = Path(directory) / "child.pid"
            child_source = (
                "import subprocess,sys,time; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                f"open({str(child_pid_file)!r},'w').write(str(p.pid)); "
                "time.sleep(60)"
            )
            session = parser_worker.ParserWorkerSession(
                deadline=time.monotonic() + 3,
                worker_script=child_source,
            )
            spawned = []
            original_start = session._start

            def capture_start():
                result = original_start()
                if session.process is not None:
                    spawned.append(session.process)
                return result

            with (
                patch.object(session, "_start", side_effect=capture_start),
                patch.object(parser_worker, "WORKER_JOB_WALL_SECONDS", 0.4),
            ):
                result = session.parse(b"x", "a.js", "javascript")
            self.assertEqual(result["status"], "parser_resource_limit")
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(spawned[0].poll())
            self.assertTrue(child_pid_file.is_file())
            child_pid = int(child_pid_file.read_text())
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    stat = Path(f"/proc/{child_pid}/stat").read_text().split()[2]
                except (FileNotFoundError, ProcessLookupError):
                    break
                if stat == "Z":
                    break
                time.sleep(0.02)
            else:
                self.fail("parser worker child survived process-group termination")

    @unittest.skipUnless(
        sys.platform.startswith("linux") and parser_worker._resource_limits_available(),
        "Linux parent-death signal support is required",
    )
    def test_linux_parent_death_signal_kills_orphaned_scope_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            worker_pid_file = Path(directory) / "worker.pid"
            worker_ready_file = Path(directory) / "worker.ready"
            worker_script = (
                "import ctypes,os,signal,time; "
                "p=int(os.environ['PALIMPSEST_PARSER_PARENT_PID']); "
                "assert os.getppid()==p; "
                "assert ctypes.CDLL(None).prctl(1,signal.SIGKILL,0,0,0)==0; "
                "assert os.getppid()==p; "
                f"open({str(worker_ready_file)!r},'w').write('ready'); "
                "time.sleep(60)"
            )
            parent_source = (
                "import sys,time; from pathlib import Path; "
                "from palimpsest.parser_worker import ParserWorkerSession; "
                "s=ParserWorkerSession(deadline=time.monotonic()+60, "
                f"worker_script={worker_script!r}); s._start(); "
                f"Path({str(worker_pid_file)!r}).write_text(str(s.process.pid)); "
                "s.parse(b'x','a.js','javascript')"
            )
            parent = subprocess.Popen(
                [sys.executable, "-c", parent_source],
                cwd=Path(__file__).resolve().parents[1],
                env=os.environ.copy(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not worker_pid_file.exists():
                    if parent.poll() is not None:
                        self.fail("indexing parent exited before starting its worker")
                    time.sleep(0.02)
                self.assertTrue(worker_pid_file.is_file())
                worker_pid = int(worker_pid_file.read_text())
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not worker_ready_file.exists():
                    if parent.poll() is not None:
                        self.fail(
                            "indexing parent exited before worker setup completed"
                        )
                    time.sleep(0.02)
                self.assertTrue(worker_ready_file.is_file())
                parent.kill()
                parent.wait(timeout=3)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        state = Path(f"/proc/{worker_pid}/stat").read_text().split()[2]
                    except (FileNotFoundError, ProcessLookupError):
                        break
                    if state == "Z":
                        break
                    time.sleep(0.02)
                else:
                    self.fail("parser worker survived unexpected parent death")
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=3)


class ParserWorkerIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.commit("def original():\n    return 1\n")
        from palimpsest.code_index import CodeIndex
        from palimpsest.store import Store

        self.store = Store(Path(self.tmp.name) / "memory.sqlite3")
        self.index = CodeIndex(self.store)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    def commit(self, text):
        (self.repo / "app.py").write_text(text)
        self.git("add", "app.py")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "snapshot",
        )

    def snapshot(self):
        with self.store.read_connection() as db:
            tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'code_%' ORDER BY name"
                )
            ]
            return {
                table: [
                    tuple(row)
                    for row in db.execute(
                        'SELECT * FROM "' + table + '" ORDER BY rowid'
                    )
                ]
                for table in tables
            }

    def test_resource_refusal_rolls_back_to_previous_complete_repository(self):
        if (
            not parser_worker._resource_limits_available()
            or not importlib.util.find_spec("tree_sitter_javascript")
        ):
            self.skipTest(
                "JavaScript grammar or process resource limits are unavailable"
            )
        js = self.repo / "app.js"
        js.write_text("export function stable(){return 1;}\n")
        self.git("add", "app.js")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "javascript baseline",
        )
        service = Service(self.store)
        service.dispatch("code_index_repository", {"path": str(self.repo)})
        before = self.snapshot()
        js.write_text(
            "export function nested(){return " + "(" * 1800 + "1" + ")" * 1800 + ";}\n"
        )
        self.git("add", "app.js")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "deep parser input",
        )
        started = []
        original_start = parser_worker.ParserWorkerSession._start

        def capture_start(session):
            result = original_start(session)
            if session.process is not None:
                started.append(session.process)
            return result

        with patch.object(parser_worker.ParserWorkerSession, "_start", capture_start):
            with self.assertRaises(OptionalParserRefusal) as raised:
                service.dispatch("code_index_repository", {"path": str(self.repo)})
        self.assertEqual(raised.exception.code, "code_parser_resource_limit")
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.index.symbol("stable"))
        self.assertEqual(self.index.symbol("nested"), [])
        self.assertTrue(started)
        self.assertTrue(all(process.poll() is not None for process in started))

    @unittest.skipUnless(
        parser_worker._resource_limits_available(),
        "POSIX parser worker resource limits are unavailable",
    )
    def test_crashed_worker_rolls_back_and_is_reaped(self):
        js = self.repo / "app.js"
        js.write_text("export function stable(){return 1;}\n")
        self.git("add", "app.js")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "javascript baseline",
        )
        self.index.index_repository(str(self.repo))
        before = self.snapshot()
        js.write_text("export function changed(){return 2;}\n")
        self.git("add", "app.js")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "changed javascript",
        )
        started = []
        original_start = parser_worker.ParserWorkerSession._start

        def capture_start(session):
            result = original_start(session)
            if session.process is not None:
                started.append(session.process)
            return result

        with (
            patch.object(parser_worker, "_WORKER", "import os; os.abort()"),
            patch.object(parser_worker.ParserWorkerSession, "_start", capture_start),
        ):
            with self.assertRaises(OptionalParserRefusal) as raised:
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertEqual(raised.exception.code, "code_parser_failed")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll())

    @unittest.skipUnless(
        parser_worker._resource_limits_available(),
        "POSIX parser worker resource limits are unavailable",
    )
    def test_malformed_worker_response_rolls_back_repository_snapshot(self):
        js = self.repo / "app.js"
        js.write_text("export function stable(){return 1;}\n")
        self.git("add", "app.js")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "javascript baseline",
        )
        self.index.index_repository(str(self.repo))
        before = self.snapshot()
        js.write_text("export function changed(){return 2;}\n")
        self.git("add", "app.js")
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "changed javascript",
        )
        invalid = b'{"status":"declarations","symbols":[{}],"edges":[]}'
        script = (
            "import os,struct; "
            f"payload={invalid!r}; "
            "os.write(1,struct.pack('>I',len(payload))+payload)"
        )
        started = []
        original_start = parser_worker.ParserWorkerSession._start

        def capture_start(session):
            result = original_start(session)
            if session.process is not None:
                started.append(session.process)
            return result

        with (
            patch.object(parser_worker, "_WORKER", script),
            patch.object(parser_worker.ParserWorkerSession, "_start", capture_start),
        ):
            with self.assertRaises(OptionalParserRefusal) as raised:
                Service(self.store).dispatch(
                    "code_index_repository", {"path": str(self.repo)}
                )
        self.assertEqual(raised.exception.code, "code_parser_failed")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll())

    def test_one_worker_is_reused_within_a_repository_scope(self):
        if not parser_worker._resource_limits_available():
            self.skipTest("POSIX parser worker resource limits are unavailable")
        samples = {
            "web.js": "export function Web(){return 1;}\n",
            "types.ts": "export type Item = { value: number };\n",
            "backend.go": "package demo\nfunc Backend() int { return 1 }\n",
            "native.rs": "pub fn native() -> i32 { 1 }\n",
            "service.java": "class Service { int run() { return 1; } }\n",
        }
        for rel, source in samples.items():
            (self.repo / rel).write_text(source)
            self.git("add", rel)
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "optional grammar fixture",
        )
        started = {}
        original_start = parser_worker.ParserWorkerSession._start

        def capture_start(session):
            result = original_start(session)
            if session.process is not None:
                started[session.process.pid] = session.process
            return result

        with patch.object(parser_worker.ParserWorkerSession, "_start", capture_start):
            result = self.index.index_repository(str(self.repo))
        self.assertEqual(result["files_indexed"], len(samples) + 1)
        self.assertEqual(len(started), 1)
        self.assertTrue(all(process.poll() is not None for process in started.values()))


if __name__ == "__main__":
    unittest.main()
