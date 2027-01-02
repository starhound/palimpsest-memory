"""Opt-in exact-wheel HTTP process restart/rollback proof on synthetic SQLite."""

from __future__ import annotations

import json
import os
import secrets
import socket
import sqlite3
import subprocess
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


class ReleasedHTTPUpgradeV023(unittest.TestCase):
    def _opener(self):
        return build_opener(ProxyHandler({}), _NoRedirect())

    def _request(self, opener, port, path, token=None, body=None, timeout=1):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            f"http://127.0.0.1:{port}{path}",
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers=headers,
            method="GET" if body is None else "POST",
        )
        return opener.open(request, timeout=timeout)

    def _denied_health(self, opener, port, token=None):
        with self.assertRaises(HTTPError) as denied:
            self._request(opener, port, "/v1/health", token=token)
        try:
            self.assertEqual(denied.exception.code, 401)
        finally:
            denied.exception.close()

    def _dispatch(self, opener, port, token, operation, args=None):
        with self._request(
            opener,
            port,
            "/v1/dispatch",
            token,
            {"operation": operation, "args": args or {}},
        ) as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read())
        self.assertEqual(set(payload), {"result"}, payload)
        self.assertIsInstance(payload["result"], dict)
        return payload["result"]

    def _free_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        # Prove the selected port is free immediately before the owned child starts.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            probe.bind(("127.0.0.1", port))
        return port

    def _assert_port_free(self, port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.25)
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))

    def _attest_release(self, runtime, expected, home, execute):
        source = (
            "import importlib,importlib.metadata,json,sys; from pathlib import Path; "
            "names=('palimpsest','adapters.global_http','contracts.operations','palimpsest.service','palimpsest.store'); "
            "mods={n:importlib.import_module(n) for n in names}; "
            "origins={n:str(Path(m.__file__).resolve()) for n,m in mods.items()}; "
            "assert all(Path(p).is_relative_to(Path(sys.prefix).resolve()) for p in origins.values()), origins; "
            "version=importlib.metadata.version('palimpsest-memory'); "
            "assert version==sys.argv[1], (version,sys.argv[1]); "
            "print(json.dumps({'version':version,'origins':origins},sort_keys=True))"
        )
        report = json.loads(execute(runtime, "-IB", "-c", source, expected, home=home))
        self.assertEqual(report["version"], expected)
        self.assertEqual(
            set(report["origins"]),
            {
                "palimpsest",
                "adapters.global_http",
                "contracts.operations",
                "palimpsest.service",
                "palimpsest.store",
            },
        )
        return report

    def _command(self, runtime, database, port, identity):
        return [
            str(runtime),
            "-IB",
            str(
                Path(__file__).resolve().parents[1] / "scripts/rehearse_sqlite_http.py"
            ),
            str(database),
            str(port),
            identity,
        ]

    def _environment(self, home, namespace, workspace, token):
        return {
            "HOME": str(home),
            "TMPDIR": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "PALIMPSEST_TOKEN": token,
            "PALIMPSEST_NAMESPACE": namespace,
            "PALIMPSEST_WORKSPACE": workspace,
        }

    def _start(
        self,
        runtime,
        expected,
        home,
        database,
        namespace,
        workspace,
        port,
        token,
        identity,
    ):
        self._assert_port_free(port)
        command = self._command(runtime, database, port, identity)
        env = self._environment(home, namespace, workspace, token)
        log = (home / f"service-{expected}-{secrets.token_hex(4)}.log").open("w+b")
        process = subprocess.Popen(
            command,
            cwd=home,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
            close_fds=True,
        )
        try:
            self.assertIsNone(
                process.poll(), f"released {expected} child exited during exec"
            )
            self.assertEqual(process.args[0], str(runtime))
            self.assertEqual(process.args, command)
            opener = self._opener()
            deadline = time.monotonic() + 15
            last_error = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    log.seek(0)
                    detail = (
                        log.read()
                        .decode("utf-8", "replace")
                        .replace(token, "[redacted]")[-3000:]
                    )
                    self.fail(
                        f"released {expected} service exited during startup: {detail}"
                    )
                try:
                    self._denied_health(opener, port)
                    break
                except (URLError, TimeoutError, ConnectionError) as exc:
                    last_error = exc
                    time.sleep(0.05)
            else:
                self.fail(
                    f"released {expected} HTTP listener never became ready: {last_error}"
                )
            # The bad-token control is required before any accepted health or write.
            self._denied_health(opener, port, "synthetic-wrong-token")
            with self._request(opener, port, "/v1/health", token) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()).get("status"), "ok")
            running = Path(f"/proc/{process.pid}/cmdline").read_bytes().split(b"\0")
            self.assertEqual(
                running[:3],
                [
                    os.fsencode(runtime),
                    b"-IB",
                    os.fsencode(runtime.with_name("palimpsest-global")),
                ],
            )
            return process, opener, log
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if not log.closed:
                log.close()
            raise

    def _stop(self, process, port, log):
        self.assertIsNone(process.poll(), "owned HTTP child exited before shutdown")
        process.terminate()
        try:
            status = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            log.close()
            self.fail("owned HTTP process did not shut down gracefully")
        log.flush()
        log.close()
        self.assertEqual(status, 0, "released HTTP service reported shutdown failure")
        self.assertFalse(
            Path(f"/proc/{process.pid}").exists(), "service PID survived wait"
        )
        self._assert_port_free(port)

    def _http_restart_matrix(self, runtimes, execute, root, baseline):
        case = root / f"http-{baseline}-to-0.22.0"
        case.mkdir(mode=0o700)
        database = case / "authority.sqlite3"
        self.assertFalse(database.exists())
        namespace = f"released-http-v023-{secrets.token_hex(8)}"
        workspace = "synthetic-http-upgrade"
        port = self._free_port()
        token = "synthetic-" + secrets.token_hex(24)
        for version in (baseline, "0.22.0"):
            self._attest_release(runtimes[version], version, case, execute)

        identities = []

        def refused(version, identity, status, reason):
            other_port = self._free_port()
            result = subprocess.run(
                self._command(runtimes[version], database, other_port, identity),
                cwd=case,
                env=self._environment(case, namespace, workspace, token),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, status)
            self.assertEqual(result.stderr.strip(), reason)
            self._assert_port_free(other_port)

        @contextmanager
        def serving(version):
            if identities:
                refused(version, "wrong-identity", 65, b"database identity mismatch")
            process, opener, log = self._start(
                runtimes[version],
                version,
                case,
                database,
                namespace,
                workspace,
                port,
                token,
                identities[0] if identities else "--new",
            )
            try:
                refused(
                    version,
                    identities[0] if identities else "--new",
                    75,
                    b"writer busy",
                )

                def dispatch(operation, args=None):
                    return self._dispatch(opener, port, token, operation, args)

                self.assertEqual(dispatch("health").get("status"), "ok")
                yield dispatch
            finally:
                self._stop(process, port, log)
            with closing(
                sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            ) as db:
                (identity,) = db.execute(
                    "SELECT value FROM schema_meta WHERE key='database_id'"
                ).fetchone()
                self.assertTrue(identity)
                identities.append(identity)
                self.assertEqual(identity, identities[0])

        def write(dispatch, content):
            row = dispatch(
                "remember", {"content": content, "source": "synthetic:released-http"}
            )
            self.assertTrue(row.get("id"))
            check_visible(dispatch, row["id"], content)
            return row["id"]

        def check_visible(dispatch, ident, content):
            row = dispatch("inspect", {"id": ident})
            self.assertEqual((row.get("id"), row.get("content")), (ident, content))

        def check_deleted(dispatch, ident):
            row = dispatch("inspect", {"id": ident})
            self.assertEqual((row.get("id"), row.get("status")), (ident, "deleted"))

        original = f"Synthetic rollback deletion witness {baseline}"
        acknowledged = f"Synthetic acknowledged post-upgrade witness {baseline}"
        with serving(baseline) as dispatch:
            victim_id = write(dispatch, original)

        with serving("0.22.0") as dispatch:
            check_visible(dispatch, victim_id, original)
            post_id = write(dispatch, acknowledged)
            self.assertNotEqual(post_id, victim_id)
            deleted = dispatch("forget", {"id": victim_id})
            self.assertEqual(
                (deleted.get("status"), deleted.get("affected_ids")),
                ("deleted", [victim_id]),
            )
            check_deleted(dispatch, victim_id)

        # Switch only the executable. Both readers must observe the same two IDs.
        for version in (baseline, "0.22.0"):
            with serving(version) as dispatch:
                check_visible(dispatch, post_id, acknowledged)
                check_deleted(dispatch, victim_id)
        self.assertEqual(len(identities), 4)

    def test_released_http_upgrade_and_rollback_on_same_sqlite_store(self):
        from tests.test_released_upgrade import PublishedUpgrade

        installer = PublishedUpgrade("runTest")
        with installer._installed_runtimes() as (root, runtimes, execute):
            for baseline in ("0.21.0", "0.20.0", "0.20.1"):
                with self.subTest(baseline=baseline):
                    self._http_restart_matrix(runtimes, execute, root, baseline)


if __name__ == "__main__":
    unittest.main()
