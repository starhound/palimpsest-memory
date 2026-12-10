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

    @staticmethod
    def stop_child(child):
        if child.is_alive():
            os.kill(child.pid, signal.SIGTERM)
            child.join(12)
        if child.is_alive():
            child.kill()
            child.join(5)
