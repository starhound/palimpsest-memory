"""Public launcher, authenticated loopback admission and scheduled recovery."""
import http.client
import json
import multiprocessing
import os
import signal
import socket
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


class BackendLauncherTests(unittest.TestCase):
    def test_failed_enrollment_preserves_claim_and_cannot_be_started_or_readopted(self):
        from palimpsest import backend_launcher as launcher
        from palimpsest.backend_supervisor import SupervisorError

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "deployment"
            options = ["enroll", "--state", str(state), "--port", "19071",
                       "--current", "0.16.1", "--target", "0.17.0", "--not-before", "10"]

            def failed_bootstrap(owner, **_options):
                owner.database.write_bytes(b"private unfinished fixture")
                raise SupervisorError("fixture bootstrap failure")

            with patch.object(launcher, "_require_profile"), \
                 patch.object(launcher.ManagedAuthority, "start", autospec=True, side_effect=failed_bootstrap) as start, \
                 patch.object(launcher, "open_generation_service") as launch:
                self.assertEqual(launcher.main(options), 1)
                start.assert_called_once()
                self.assertEqual(launcher.main(options), 1)
                start.assert_called_once()
                self.assertEqual(launcher.main(["serve", "--state", str(state)]), 1)
                launch.assert_not_called()
            self.assertFalse((state / "deployment.json").exists())
            self.assertEqual((state / "bootstrap" / "authority.sqlite3").read_bytes(), b"private unfinished fixture")

    def test_unenrolled_directory_refuses_before_spawn(self):
        from palimpsest import backend_launcher as launcher
        from palimpsest import backend_promotion as promotion

        with tempfile.TemporaryDirectory() as directory, patch.object(promotion.subprocess, "Popen") as spawn:
            self.assertEqual(launcher.main(["serve", "--state", directory]), 1)
            spawn.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires verified wheels and Bubblewrap")
    def test_scheduled_foreground_command_admits_authenticated_client_and_preserves_write(self):
        from palimpsest import backend_launcher as launcher
        from palimpsest import backend_promotion as promotion
        from palimpsest.backend_generation_journal import GenerationJournal
        from palimpsest.backend_supervisor import _wait_pidfd
        from palimpsest.backend_update_journal import JournalError

        with tempfile.TemporaryDirectory() as directory, socket.socket() as reservation:
            state = Path(directory) / "deployment"
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
            self.assertEqual(launcher.main(["enroll", "--state", str(state), "--port", str(port),
                                           "--current", "0.16.1", "--target", "0.17.0", "--not-before", "10"]), 0)
            config = state / "deployment.json"
            descriptor = config.read_bytes()
            token = (state / "credential").read_text().strip()
            runtime = state / "runtime"
            binding = promotion._sha((runtime / "enrollment.json").read_bytes())
            with GenerationJournal.open(runtime / "control", binding=binding) as journal:
                candidate = journal.state()["candidate"]
            with patch.object(promotion.subprocess, "Popen") as spawn:
                config.write_bytes(descriptor.replace(b'"sqlite"', b'"opensearch"'))
                self.assertEqual(launcher.main(["serve", "--state", str(state)]), 1)
                spawn.assert_not_called()
            config.write_bytes(descriptor)
            reservation.close()

            def request(operation=None, args=None, *, auth=token):
                with_socket = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    headers = {} if auth is None else {"Authorization": "Bearer " + auth}
                    if operation is None:
                        with_socket.request("GET", "/v1/health", headers=headers)
                    else:
                        headers["Content-Type"] = "application/json"
                        with_socket.request("POST", "/v1/dispatch", json.dumps({"operation": operation, "args": args}), headers)
                    reply = with_socket.getresponse()
                    return reply.status, json.loads(reply.read())
                finally:
                    with_socket.close()

            ctx = multiprocessing.get_context("fork")
            clock = ctx.Value("i", 9)
            waiting = ctx.Event()
            accepted = ctx.Event()
            original = launcher.open_generation_service
            handle = launcher._LoopbackHandler.handle

            def serve():
                from contextlib import contextmanager

                @contextmanager
                def observe(*args, **kwargs):
                    try:
                        with original(*args, **kwargs, now=clock.value) as dispatch:
                            yield dispatch
                    except promotion.PromotionNotDue:
                        waiting.set()
                        raise

                def observe_client(handler):
                    accepted.set()
                    return handle(handler)

                with patch.object(launcher, "open_generation_service", observe), \
                     patch.object(launcher._LoopbackHandler, "handle", observe_client):
                    raise SystemExit(launcher.main(["serve", "--state", str(state)]))

            def start():
                process = ctx.Process(target=serve)
                process.start()
                self.addCleanup(self.stop_child, process)
                return process

            child = start()
            self.assertTrue(waiting.wait(15), child.exitcode)
            with self.assertRaises(ConnectionRefusedError):
                request()
            clock.value = 10
            self.wait_for_health(request, child)
            self.assertEqual(request(auth=None)[0], 401)
            self.assertEqual(request("remember", {"content": "must not be written"}, auth="wrong")[0], 401)
            self.assertEqual(request("forget", {"id": "not-allowed"})[0], 400)
            with self.assertRaisesRegex(JournalError, "already owned"):
                with GenerationJournal.open(runtime / "control", binding=binding):
                    self.fail("admission lease released while serving")
            text = "write acknowledged by the public client boundary"
            status, reply = request("remember", {"content": text, "source": "launcher-test"})
            self.assertEqual(status, 200)
            record_id = reply["result"]["id"]
            db_path = runtime / "control" / "generation.sqlite3"
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT active,phase FROM generation").fetchone(), (candidate, "admitted"))
                pid, = db.execute("SELECT pid FROM launch").fetchone()
            fd = os.pidfd_open(pid)
            try:
                child.kill()
                child.join(8)
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                self.assertTrue(_wait_pidfd(fd, 8), "old service namespace still active")
            finally:
                os.close(fd)
            with GenerationJournal.open(runtime / "control", binding=binding) as journal:
                self.assertEqual(journal.state()["active"], candidate)
            restarted = start()
            self.wait_for_health(request, restarted)
            status, reply = request("inspect", {"id": record_id})
            self.assertEqual((status, reply["result"]["id"], reply["result"]["content"]), (200, record_id, text))
            accepted.clear()
            with socket.create_connection(("127.0.0.1", port), timeout=2) as partial:
                partial.sendall(b"POST /v1/dispatch HTTP/1.0\r\n")  # Never finish the request headers.
                self.assertTrue(accepted.wait(2))
                started = time.monotonic()
                restarted.terminate()
                restarted.join(9)
                self.assertEqual(restarted.exitcode, 0)
                self.assertLess(time.monotonic() - started, 9)
                self.assertEqual(partial.recv(1), b"")
            with GenerationJournal.open(runtime / "control", binding=binding) as journal:
                self.assertIsNone(journal.launch())
                journal.begin_launch(candidate)  # An ambiguous prior process launch, no pidfd receipt.
            with patch.object(promotion.subprocess, "Popen") as spawn:
                self.assertEqual(launcher.main(["serve", "--state", str(state)]), 1)
                spawn.assert_not_called()

    def wait_for_health(self, request, child):
        deadline = time.monotonic() + 20
        while child.is_alive() and time.monotonic() < deadline:
            try:
                status, result = request()
            except (ConnectionError, TimeoutError):
                time.sleep(.05)
            else:
                self.assertEqual((status, result["engine"]), (200, "Palimpsest"))
                return
        self.fail(f"foreground service failed to start: {child.exitcode}")

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires verified wheels and Bubblewrap")
    def test_serving_update_keeps_the_latest_acknowledged_write(self):
        self.exercise_serving_update()

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires verified wheels and Bubblewrap")
    def test_serving_update_failed_post_switch_probe_resumes_the_drained_generation(self):
        self.exercise_serving_update(refusal="selected")

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires verified wheels and Bubblewrap")
    def test_serving_update_refuses_startup_ddl_and_resumes_prior(self):
        self.exercise_serving_update(refusal="trial-ddl")

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires verified wheels and Bubblewrap")
    def test_serving_update_reaps_a_trial_that_exits_before_readiness(self):
        self.exercise_serving_update(refusal="trial-startup")

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires verified wheels and Bubblewrap")
    def test_serving_update_interrupted_before_preparation_refuses_without_retry(self):
        self.exercise_serving_update(refusal="crash-trial")

    def exercise_serving_update(self, refusal=None):
        from palimpsest import backend_launcher as launcher
        from palimpsest import backend_promotion as promotion
        from palimpsest.backend_generation_journal import GenerationJournal
        from palimpsest.backend_supervisor import _wait_pidfd

        ctx = multiprocessing.get_context("fork")
        clock = ctx.Value("i", 10)
        with tempfile.TemporaryDirectory() as directory, socket.socket() as reservation:
            state = Path(directory) / "deployment"
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
            common = ["--state", str(state)]
            self.assertEqual(launcher.main(["enroll", *common, "--port", str(port), "--current", "0.16.1"]), 0)
            token = (state / "credential").read_text().strip()
            runtime, _, options = launcher._deployment(state)
            with GenerationJournal.open(runtime / "control", binding=options["binding"]) as journal:
                old = journal.state()["active"]
            command = ["schedule", *common, "--target", "0.17.0", "--not-before", "20"]
            self.assertEqual(launcher.main(command), 0)
            self.assertEqual(launcher.main(command), 0)  # Exact pending replay.
            reservation.close()

            def request(operation=None, args=None):
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
                    if operation is None:
                        conn.request("GET", "/v1/health", headers=headers)
                    else:
                        conn.request("POST", "/v1/dispatch", json.dumps({"operation": operation, "args": args}), headers)
                    reply = conn.getresponse()
                    return reply.status, json.loads(reply.read())

            probed = ctx.Event()
            rejected = ctx.Event()
            real_listener = promotion._listener
            from palimpsest import backend_managed_service
            inventory = backend_managed_service._inventory
            real_qualify = promotion._qualify

            def qualify(*args, **kwargs):
                if refusal == "crash-trial":
                    os.kill(os.getpid(), signal.SIGKILL)
                return real_qualify(*args, **kwargs)

            def inject_trial_change(data):
                if refusal == "trial-ddl" and data.name.startswith(".trial-") and not rejected.is_set():
                    with closing(sqlite3.connect(data / promotion._DB)) as db:
                        db.execute("CREATE TABLE forbidden_startup_delta (id INTEGER PRIMARY KEY)")
                        db.commit()
                    rejected.set()
                return inventory(data)

            def observe(tree, data, before, packet, **kwargs):
                from contextlib import contextmanager

                @contextmanager
                def run():
                    if data.parent.name != old and not probed.is_set():
                        if refusal == "selected":
                            wrong = promotion._verified_payload("wrong-fixture-token", options["record_id"],
                                                                options["content_sha256"], writable_trial=True, persistent=True)
                            try:
                                with real_listener(tree, data, before, wrong, **kwargs):
                                    self.fail("bad credential admitted")
                            except promotion._ReapedProbeRefusal:
                                rejected.set()
                                raise
                        probed.set()
                    with real_listener(tree, data, before, packet, **kwargs) as dispatch:
                        yield dispatch
                return run()

            def serve():
                driver = backend_managed_service._DRIVER
                if refusal == "trial-startup":
                    gate = "from adapters.global_http import _ShutdownFlag, serve"
                    driver = driver.replace(gate, gate + "\nif writable_trial and not persistent: raise SystemExit(21)")
                    rejected.set()
                with patch.object(backend_managed_service, "_DRIVER", driver), \
                     patch.object(launcher, "_utc_now", side_effect=lambda: clock.value), \
                     patch.object(promotion, "_listener", observe), \
                     patch.object(promotion, "_qualify", qualify), \
                     patch.object(backend_managed_service, "_inventory", inject_trial_change):
                    raise SystemExit(launcher.main(["serve", *common]))

            def start():
                child = ctx.Process(target=serve)
                child.start()
                self.addCleanup(self.stop_child, child)
                return child

            def selection():
                path = runtime / "control" / "generation.sqlite3"
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    return db.execute("SELECT active,phase,(SELECT pid FROM launch) FROM generation").fetchone()

            child = start()
            self.wait_for_health(request, child)
            text = "written only to the active v0.16.1 generation before its scheduled update"
            status, reply = request("remember", {"content": text, "source": "serving-cutover-test"})
            self.assertEqual(status, 200)
            record_id = reply["result"]["id"]
            first, phase, old_pid = selection()
            self.assertEqual((first, phase), (old, "idle"))
            old_fd = os.pidfd_open(old_pid)
            self.addCleanup(os.close, old_fd)
            self.assertFalse(probed.is_set())
            self.assertEqual(list(runtime.glob("backup-update-*")), [])
            self.assertEqual(launcher.main(command), 1)  # Exact owner is still serving.
            clock.value = 20
            if refusal == "crash-trial":
                child.join(20)
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                self.assertTrue(_wait_pidfd(old_fd, 0))
                self.assertEqual(selection(), (old, "idle", None))
                backups = list(runtime.glob("backup-update-*/source.sqlite3"))
                self.assertEqual(len(backups), 1)
                with patch.object(promotion.subprocess, "Popen") as spawn:
                    self.assertEqual(launcher.main(["serve", *common]), 1)
                    spawn.assert_not_called()
                self.assertEqual(list(runtime.glob("backup-update-*/source.sqlite3")), backups)
                return
            deadline = time.monotonic() + 30
            while child.is_alive() and time.monotonic() < deadline:
                selected, phase, pid = selection()
                if refusal:
                    if rejected.is_set() and (selected, phase) == (old, "idle") and pid not in (None, old_pid):
                        break
                elif selected != old and phase == "admitted":
                    break
                time.sleep(.05)
            else:
                self.fail(f"scheduled update did not admit a new generation: {child.exitcode}")
            self.assertTrue(_wait_pidfd(old_fd, 0), "the pre-cutover namespace is still alive")
            self.wait_for_health(request, child)

            def assert_retained():
                status, reply = request("inspect", {"id": record_id})
                self.assertEqual((status, reply["result"]["id"], reply["result"]["content"]), (200, record_id, text))

            assert_retained()
            backups = list(runtime.glob("backup-update-*/source.sqlite3"))
            self.assertEqual(len(backups), 1)
            backup_inventory = promotion._inventory(backups[0].parent)
            self.assertIn("evidence.json", backup_inventory)
            evidence = json.loads((backups[0].parent / "evidence.json").read_bytes())
            for key, suffix in (("capture_key", ".capture-key"), ("attribution_key", ".attribution-key")):
                self.assertEqual(backups[0].name + suffix in backup_inventory, evidence[key]["state"] == "included")
            with closing(sqlite3.connect(backups[0].as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT id,content FROM memories WHERE id=?", (record_id,)).fetchall(),
                                 [(record_id, text)])
            post_text = "acknowledged only after final client admission"
            status, reply = request("remember", {"content": post_text, "source": "serving-cutover-test"})
            self.assertEqual(status, 200)
            post_id = reply["result"]["id"]
            db_path = runtime / "control" / "generation.sqlite3"
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
                pid, = db.execute("SELECT pid FROM launch").fetchone()
            fd = os.pidfd_open(pid)
            try:
                child.kill()
                child.join(8)
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                self.assertTrue(_wait_pidfd(fd, 8))
            finally:
                os.close(fd)
            restarted = start()
            self.wait_for_health(request, restarted)
            assert_retained()
            status, reply = request("inspect", {"id": post_id})
            self.assertEqual((status, reply["result"]["id"], reply["result"]["content"]), (200, post_id, post_text))
            self.assertEqual(promotion._inventory(backups[0].parent), backup_inventory)
            self.stop_child(restarted)
            self.assertEqual(restarted.exitcode, 0)
            self.assertEqual(selection(), (selected, "idle", None))
            with GenerationJournal.open(runtime / "control", binding=options["binding"]) as journal:
                self.assertIsNone(journal.schedule())
            if not refusal:
                self.assertEqual(launcher.main(command), 0)  # Already active: no new attempt.
                with GenerationJournal.open(runtime / "control", binding=options["binding"]) as journal:
                    self.assertIsNone(journal.schedule())

    @staticmethod
    def stop_child(child):
        if child.is_alive():
            os.kill(child.pid, signal.SIGTERM)
            child.join(12)
        if child.is_alive():
            child.kill()
            child.join(5)
