import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from palimpsest.native_tls_inspection import inspect_tls_endpoint
from palimpsest.service import Service
from palimpsest.store import Store


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class QuietTLSServer(ThreadingHTTPServer):
    def handle_error(self, *_args):
        pass


class NativeTLSInspectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest(
                "openssl is required for disposable TLS certificates"
            )
        cls.temp = tempfile.TemporaryDirectory()
        cls.directory = Path(cls.temp.name)
        cls.ca = cls.directory / "test-ca.pem"
        cls.ca_key = cls.directory / "test-ca.key"
        cls.csr = cls.directory / "leaf.csr"
        cls.leaf_key = cls.directory / "leaf.key"
        cls.leaf = cls.directory / "leaf.pem"
        cls.expired_leaf = cls.directory / "expired.pem"
        cls.ext = cls.directory / "extensions.cnf"
        cls.ca_config = cls.directory / "ca.cnf"
        cls.ca_database = cls.directory / "index.txt"
        cls.ca_serial = cls.directory / "ca.serial"
        cls.ca_database.touch()
        cls.ca_serial.write_text("2000\n")
        cls.ext.write_text(
            "subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n"
        )
        cls._openssl(
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(cls.ca_key),
            "-out",
            str(cls.ca),
            "-days",
            "3",
            "-subj",
            "/CN=Palimpsest disposable test CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        )
        cls._openssl(
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(cls.leaf_key),
            "-out",
            str(cls.csr),
            "-subj",
            "/CN=localhost",
        )
        cls._openssl(
            "x509",
            "-req",
            "-in",
            str(cls.csr),
            "-CA",
            str(cls.ca),
            "-CAkey",
            str(cls.ca_key),
            "-CAcreateserial",
            "-out",
            str(cls.leaf),
            "-days",
            "2",
            "-extfile",
            str(cls.ext),
        )
        cls.ca_config.write_text(
            f"""[ ca ]\ndefault_ca = CA_default\n[ CA_default ]\ndir = {cls.directory}\ndatabase = {cls.ca_database}\nnew_certs_dir = {cls.directory}\ncertificate = {cls.ca}\nprivate_key = {cls.ca_key}\nserial = {cls.ca_serial}\ndefault_md = sha256\npolicy = policy_any\nunique_subject = no\n[ policy_any ]\ncommonName = supplied\n[ server_cert ]\nbasicConstraints = CA:FALSE\nsubjectAltName = DNS:localhost\nextendedKeyUsage = serverAuth\n"""
        )
        cls._openssl(
            "ca",
            "-batch",
            "-config",
            str(cls.ca_config),
            "-in",
            str(cls.csr),
            "-out",
            str(cls.expired_leaf),
            "-startdate",
            "20200101000000Z",
            "-enddate",
            "20210101000000Z",
            "-extensions",
            "server_cert",
        )

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def _openssl(cls, *args):
        subprocess.run(
            ["openssl", *args],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )

    def _server(self, certificate=None):
        certificate = certificate or self.leaf
        server = QuietTLSServer(("127.0.0.1", 0), QuietHandler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, self.leaf_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_valid_certificate_reports_alias_window_and_strict_verification(self):
        server = self._server()
        result = inspect_tls_endpoint(
            f"https://localhost:{server.server_port}",
            alias="search-prod",
            backend="opensearch",
            ca_file=str(self.ca),
            timeout=1,
        )
        self.assertEqual(result["verification_result"], "verified")
        self.assertTrue(result["verified"])
        self.assertEqual(result["endpoint_alias"], "search-prod")
        self.assertEqual(result["backend"], "opensearch")
        self.assertTrue(result["valid_from"].endswith("Z"))
        self.assertTrue(result["valid_until"].endswith("Z"))
        self.assertGreaterEqual(result["days_until_expiry"], 1)
        self.assertNotIn("localhost", str(result))

    def test_wrong_hostname_and_untrusted_ca_are_distinct_refusals(self):
        server = self._server()
        wrong_host = inspect_tls_endpoint(
            f"https://127.0.0.1:{server.server_port}",
            alias="native",
            backend="elasticsearch",
            ca_file=str(self.ca),
            timeout=1,
        )
        untrusted = inspect_tls_endpoint(
            f"https://localhost:{server.server_port}",
            alias="native",
            backend="elasticsearch",
            timeout=1,
        )
        self.assertEqual(wrong_host["verification_result"], "hostname_mismatch")
        self.assertEqual(untrusted["verification_result"], "untrusted_certificate")
        self.assertFalse(wrong_host["verified"])
        self.assertFalse(untrusted["verified"])

    def test_expired_certificate_fails_strict_validation(self):
        server = self._server(self.expired_leaf)
        result = inspect_tls_endpoint(
            f"https://localhost:{server.server_port}",
            alias="native",
            backend="opensearch",
            ca_file=str(self.ca),
            timeout=1,
        )
        self.assertEqual(result["verification_result"], "expired_certificate")
        self.assertIsNone(
            result["valid_until"],
            "failed strict verification does not expose an unverified certificate window",
        )

    def test_unreachable_endpoint_and_plain_http_are_bounded_and_truthful(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        result = inspect_tls_endpoint(
            f"https://127.0.0.1:{port}",
            alias="native",
            backend="elasticsearch",
            timeout=0.2,
        )
        self.assertEqual(result["verification_result"], "unreachable")
        self.assertLessEqual(result["probe_timeout_seconds"], 5)
        plain = inspect_tls_endpoint(
            "http://127.0.0.1:9200", alias="native", backend="elasticsearch"
        )
        self.assertEqual(plain["verification_result"], "tls_not_configured")

    def test_blocked_resolver_and_tls_handshake_are_killed_and_reaped(self):
        worker = Path(__file__).parents[1] / "palimpsest" / "native_tls_probe_worker.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for phase in ("resolver", "handshake"):
                with self.subTest(phase=phase):
                    pid_file = root / f"{phase}.pid"
                    if phase == "resolver":
                        script = (
                            "import os,runpy,socket,time\n"
                            f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                            "socket.getaddrinfo=lambda *a, **k: time.sleep(30)\n"
                        )
                    else:
                        script = (
                            "import os,runpy,ssl,time\n"
                            f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                            "ssl.SSLContext.wrap_socket=lambda *a, **k: time.sleep(30)\n"
                        )
                    script += f"runpy.run_path({str(worker)!r}, run_name='__main__')\n"
                    blocker = root / f"{phase}.py"
                    blocker.write_text(script)
                    if phase == "handshake":
                        server = self._server()
                        endpoint = f"https://localhost:{server.server_port}"
                    else:
                        endpoint = "https://127.0.0.1:1"
                    with patch("palimpsest.native_tls_inspection._WORKER", blocker):
                        started = time.monotonic()
                        result = inspect_tls_endpoint(
                            endpoint,
                            alias="local-fixture",
                            backend="opensearch",
                            timeout=0.4,
                        )
                    elapsed = time.monotonic() - started
                    self.assertEqual(result["verification_result"], "timeout")
                    self.assertLess(elapsed, 2.0)
                    pid = int(pid_file.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)

    def test_worker_uses_one_deadline_across_addresses_and_tls_handshake(self):
        from palimpsest import native_tls_probe_worker as worker

        now = [0.0]
        timeouts = []
        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.2", 443)),
        ]

        class FakeSocket:
            def settimeout(self, value):
                timeouts.append(value)

            def connect(self, _address):
                now[0] += 0.15
                raise OSError("fixture refusal")

            def close(self):
                pass

        def getaddrinfo(*_args, **_kwargs):
            now[0] += 0.2
            return addresses

        with (
            patch.object(worker.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(worker.socket, "getaddrinfo", side_effect=getaddrinfo),
            patch.object(worker.socket, "socket", side_effect=lambda *_a: FakeSocket()),
        ):
            result = worker.inspect("fixture.invalid", 443, None, 1.0)
        self.assertEqual(result["verification_result"], "unreachable")
        self.assertEqual(len(timeouts), 2)
        self.assertAlmostEqual(timeouts[0], 0.8)
        self.assertAlmostEqual(timeouts[1], 0.65)

        now[0] = 0.0
        timeouts.clear()

        class ConnectedSocket(FakeSocket):
            def connect(self, _address):
                now[0] += 0.3

        class FakePeer:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def settimeout(self, value):
                timeouts.append(value)

            def do_handshake(self):
                now[0] += 0.35

            def getpeercert(self):
                return {
                    "notBefore": "Nov  4 00:00:00 2026 GMT",
                    "notAfter": "Nov  7 00:00:00 2026 GMT",
                }

        def wrap_socket(context, raw, *, server_hostname, do_handshake_on_connect):
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertEqual(server_hostname, "fixture.invalid")
            self.assertFalse(do_handshake_on_connect)
            return FakePeer()

        with (
            patch.object(worker.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(worker.socket, "getaddrinfo", return_value=addresses[:1]),
            patch.object(worker.socket, "socket", side_effect=lambda *_a: ConnectedSocket()),
            patch.object(ssl.SSLContext, "wrap_socket", wrap_socket),
        ):
            result = worker.inspect("fixture.invalid", 443, None, 1.0)
        self.assertEqual(result["verification_result"], "verified")
        self.assertEqual(len(timeouts), 3)
        for actual, expected in zip(timeouts, [1.0, 0.7, 0.7], strict=True):
            self.assertAlmostEqual(actual, expected)

    def test_invalid_ca_and_alias_are_fixed_results_without_path_or_host(self):
        bad_ca = inspect_tls_endpoint(
            "https://localhost:443",
            alias="native",
            backend="opensearch",
            ca_file="/private/fixture-ca.pem",
        )
        self.assertEqual(bad_ca["verification_result"], "trust_configuration_error")
        self.assertNotIn("fixture-ca", str(bad_ca))
        with self.assertRaisesRegex(ValueError, "invalid TLS endpoint alias"):
            inspect_tls_endpoint(
                "https://localhost:443", alias="bad alias", backend="opensearch"
            )

    def test_probe_subprocess_keeps_only_trust_overrides_not_application_secrets(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"verification_result":"unreachable"}', stderr=""
        )
        with (
            patch.dict(
                os.environ,
                {
                    "SSL_CERT_FILE": "/etc/ssl/custom-roots.pem",
                    "SSL_CERT_DIR": "/etc/ssl/custom-roots",
                    "PALIMPSEST_API_TOKEN": "must-not-inherit",
                    "SSLKEYLOGFILE": "/tmp/must-not-write-keys",
                },
                clear=False,
            ),
            patch("palimpsest.native_tls_inspection.subprocess.run", return_value=completed) as run,
        ):
            result = inspect_tls_endpoint(
                "https://localhost:443", alias="native", backend="opensearch"
            )
        child_env = run.call_args.kwargs["env"]
        expected_env = {
            "LC_ALL": "C.UTF-8",
            "SSL_CERT_FILE": "/etc/ssl/custom-roots.pem",
            "SSL_CERT_DIR": "/etc/ssl/custom-roots",
        }
        if sys.platform == "linux":
            expected_env["LD_LIBRARY_PATH"] = str(Path(sys.base_prefix).resolve() / "lib")
        self.assertEqual(child_env, expected_env)
        self.assertEqual(result["verification_result"], "unreachable")

    @unittest.skipUnless(sys.platform == "linux", "ELF runtime library path")
    def test_worker_uses_only_interpreter_library_directory(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"verification_result":"unreachable"}', stderr=""
        )
        with (
            patch.dict(os.environ, {
                "LD_LIBRARY_PATH": "/untrusted/ambient-libraries",
                "LD_PRELOAD": "/untrusted/preload.so",
                "PYTHONPATH": "/untrusted/python",
                "PYTHONHOME": "/untrusted/home",
                "PALIMPSEST_API_TOKEN": "must-not-inherit",
            }),
            patch("palimpsest.native_tls_inspection.subprocess.run", return_value=completed) as run,
        ):
            inspect_tls_endpoint("https://localhost:443", alias="fixture", backend="opensearch")
        child_env = run.call_args.kwargs["env"]
        self.assertEqual(child_env.get("LD_LIBRARY_PATH"), str(Path(sys.base_prefix).resolve() / "lib"))
        for name in ("LD_PRELOAD", "PYTHONPATH", "PYTHONHOME", "PALIMPSEST_API_TOKEN"):
            self.assertNotIn(name, child_env)
        self.assertNotIn("/untrusted", str(child_env))

    def test_service_operation_is_admin_only_and_does_not_audit_probe_results(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(
                Path(directory) / "memory.sqlite3", namespace="n", workspace="w"
            )
            server = self._server()
            config = {
                "PALIMPSEST_NATIVE_VECTOR_BACKEND": "opensearch",
                "PALIMPSEST_NATIVE_VECTOR_URL": f"https://localhost:{server.server_port}",
                "PALIMPSEST_NATIVE_VECTOR_INDEX": "vectors",
                "PALIMPSEST_NATIVE_VECTOR_DIMENSION": "2",
                "PALIMPSEST_NATIVE_VECTOR_CA_FILE": str(self.ca),
                "PALIMPSEST_NATIVE_VECTOR_ALIAS": "staging-search",
            }
            with patch.dict(os.environ, config, clear=True):
                service = Service(store, require_principal=True)
                admin = service.security.provision(
                    "owner", "test", "w", role="admin", token="admin-token"
                )
                reader = service.security.provision(
                    "reader", "test", "w", role="agent", token="reader-token"
                )
                admin_principal = service.security.authenticate(admin["token"], "w")
                reader_principal = service.security.authenticate(reader["token"], "w")
                with store._connection() as db:
                    before = db.execute(
                        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
                    ).fetchall()
                watcher = sqlite3.connect(store._path)
                data_version = watcher.execute("PRAGMA data_version").fetchone()[0]
                with self.assertRaises(PermissionError):
                    service.dispatch(
                        "native_tls_inspect", {}, principal=reader_principal
                    )
                with self.assertRaises(PermissionError):
                    service.dispatch("native_tls_inspect", {})
                with patch.object(
                    store,
                    "read_session",
                    side_effect=AssertionError(
                        "TLS probe cannot hold a SQLite snapshot"
                    ),
                ):
                    result = service.dispatch(
                        "native_tls_inspect", {}, principal=admin_principal
                    )
                self.assertEqual(result["state"], "inspected")
                endpoint = result["endpoints"][0]
                self.assertEqual(endpoint["endpoint_alias"], "staging-search")
                self.assertEqual(endpoint["verification_result"], "verified")
                self.assertNotIn("localhost", str(result))
                with store._connection() as db:
                    after = db.execute(
                        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
                    ).fetchall()
                    self.assertEqual(
                        after,
                        before,
                        "read-only certificate inspection and refusals do not write schema or rows",
                    )
                self.assertEqual(
                    watcher.execute("PRAGMA data_version").fetchone()[0],
                    data_version,
                    "authorized probe and denials leave database rows unchanged",
                )
                watcher.close()


if __name__ == "__main__":
    unittest.main()
