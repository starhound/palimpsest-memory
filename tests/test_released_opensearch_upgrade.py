"""Offline identity-fence regressions and opt-in published-wheel upgrade test."""

import argparse
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

from tests import released_opensearch_step as step
from tests.test_released_upgrade import PINS

INDEX = "palimpsest-upgrade-" + "a" * 32
CLUSTER_UUID = "contract-cluster-uuid"
INDEX_UUID = "created-index-uuid"
FIXTURE = Path(__file__).resolve().with_name("released_opensearch_step.py")


def _owned_identity(process, port):
    def read(path):
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
            conn.request("GET", path)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("unexpected disposable node response")
            return json.loads(response.read(1_048_576))

    info = read("/")
    nodes = read("/_nodes/_local/process")["nodes"]
    if (
        [node["process"]["id"] for node in nodes.values()] != [process.pid]
        or process.poll() is not None
        or info["cluster_name"] != step._CLUSTER_NAME
        or info["name"] != step._NODE_NAME
        or info["version"]["number"] != step._OPENSEARCH_VERSION
        or info["version"]["distribution"] != "opensearch"
    ):
        raise RuntimeError("listener is not the owned OpenSearch node")
    value = info["cluster_uuid"]
    if value == "_na_":
        return None
    step._validate_cluster_uuid(value)
    return value


def _stop_owned_process(process, home):
    failures = []

    def poll():
        try:
            return process.poll()
        except BaseException as exc:
            failures.append(exc)
            return None

    exited = poll() is not None
    if not exited:
        try:
            process.terminate()
        except BaseException as exc:
            failures.append(exc)
        try:
            returncode = process.wait(timeout=45)
        except subprocess.TimeoutExpired:
            pass
        except BaseException as exc:
            failures.append(exc)
        else:
            exited = returncode is not None
        if not exited:
            exited = poll() is not None

    if not exited:
        try:
            process.kill()
        except BaseException as exc:
            failures.append(exc)
        try:
            returncode = process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        except BaseException as exc:
            failures.append(exc)
        else:
            exited = returncode is not None
        if not exited:
            exited = poll() is not None

    if not exited:
        message = (
            f"owned OpenSearch process exit unconfirmed; node data retained at {home}"
        )
        if failures:
            raise RuntimeError(message) from failures[0]
        raise RuntimeError(message)

    try:
        shutil.rmtree(home)
    except OSError as exc:
        raise RuntimeError(
            f"owned OpenSearch process exited; node data cleanup failed at {home}"
        ) from exc
    if failures:
        raise RuntimeError(
            "owned OpenSearch process exited after a shutdown error; node data removed"
        ) from failures[0]


@contextmanager
def _owned_node(parent, binary):
    """Retain private node files unless the direct child is confirmed reaped."""
    outer = Path(parent).resolve()
    home = Path(
        tempfile.mkdtemp(
            dir=outer.parent,
            prefix="released-opensearch-node-",
        )
    )
    process = None
    primary = None
    try:
        os.chmod(home, 0o700)
        with (
            closing(socket.socket()) as http_sock,
            closing(socket.socket()) as transport,
        ):
            http_sock.bind(("127.0.0.1", 0))
            transport.bind(("127.0.0.1", 0))
            port = http_sock.getsockname()[1]
            peer = transport.getsockname()[1]
        with (home / "startup.log").open("wb") as log:
            process = subprocess.Popen(
                [
                    str(binary),
                    f"-Ecluster.name={step._CLUSTER_NAME}",
                    f"-Enode.name={step._NODE_NAME}",
                    "-Enetwork.host=127.0.0.1",
                    f"-Ehttp.port={port}",
                    f"-Etransport.port={peer}",
                    "-Ediscovery.type=single-node",
                    "-Eplugins.security.disabled=true",
                    f"-Epath.data={home / 'data'}",
                    f"-Epath.logs={home / 'logs'}",
                ],
                cwd=binary.parent.parent,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(home),
                    "TMPDIR": str(home),
                    "LANG": "C.UTF-8",
                    "OPENSEARCH_TMPDIR": str(home),
                    "OPENSEARCH_JAVA_OPTS": "-Xms768m -Xmx768m -XX:ActiveProcessorCount=2",
                },
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            deadline = time.monotonic() + 120
            cluster_uuid = None
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    cluster_uuid = _owned_identity(process, port)
                except (OSError, http.client.HTTPException):
                    pass
                if cluster_uuid:
                    break
                time.sleep(0.5)
            if not cluster_uuid:
                raise RuntimeError("owned OpenSearch fixture did not start")
            yield str(port), cluster_uuid
            if _owned_identity(process, port) != cluster_uuid:
                raise RuntimeError("disposable node identity changed")
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if process is None:
            shutil.rmtree(home)
        else:
            try:
                _stop_owned_process(process, home)
            except BaseException as cleanup_error:
                if primary is None:
                    raise
                # Preserve the original failure and make the retained path visible
                # on Python 3.10 as well as versions with exception notes.
                annotate = getattr(primary, "add_note", None)
                if callable(annotate):
                    annotate(str(cleanup_error))
                else:
                    raise primary from cleanup_error


class _FakeBackend:
    index = INDEX

    def __init__(self, *, cluster_uuid=CLUSTER_UUID, index_uuid=INDEX_UUID):
        self.cluster_uuid = cluster_uuid
        self.index_uuid = index_uuid
        self.calls = []

    def _request(self, method, path, body=None, **kwargs):
        self.calls.append((method, path, body, kwargs))
        if path == "/" and kwargs.get("root") is True:
            return {
                "name": "disposable-scale64-node",
                "cluster_name": "palimpsest-authority-contract-test",
                "cluster_uuid": self.cluster_uuid,
                "version": {"distribution": "opensearch", "number": "3.9.0"},
            }
        if path == "":
            return {
                self.index: {
                    "mappings": {"properties": {}},
                    "aliases": {},
                    "settings": {"index": {"uuid": self.index_uuid}},
                }
            }
        raise AssertionError(f"unexpected fixture read: {method} {path}")


class _CreatingBackend(_FakeBackend):
    """Return the settings shape observed on a disposable OpenSearch 3.9 node."""

    def __init__(self, **settings):
        super().__init__()
        self.settings = {
            "knn": "true",
            "number_of_replicas": "0",
            "knn.derived_source": {"enabled": "false"},
            **settings,
        }
        self.exists = False

    def _request(self, method, path, body=None, **kwargs):
        self.calls.append((method, path, body, kwargs))
        if path == "/":
            self.calls.pop()
            return super()._request(method, path, body, **kwargs)
        if path != "":
            raise AssertionError("unexpected path")
        if method == "PUT" and not self.exists:
            self.exists = True
            return {"acknowledged": True, "index": self.index}
        if method == "DELETE" and self.exists:
            self.exists = False
            return {"acknowledged": True}
        if method != "GET":
            raise AssertionError("unexpected write")
        if not self.exists:
            return {"status": 404, "error": {"type": "index_not_found_exception"}}
        return {
            self.index: {
                "settings": {"index": {"uuid": self.index_uuid, **self.settings}}
            }
        }


class OfflineIdentityFenceTests(unittest.TestCase):
    def test_nested_settings_match_the_disposable_node(self):
        backend = _CreatingBackend()
        self.assertEqual(step.create_index(backend, {}, CLUSTER_UUID), INDEX_UUID)
        self.assertTrue(backend.exists)

    def test_no_remote_delete_when_identity_changes_after_a_successful_check(self):
        class Replacement(_CreatingBackend):
            def _request(self, method, path, body=None, **kwargs):
                if method == "DELETE":
                    self.cluster_uuid = "replacement-cluster"
                    self.index_uuid = "replacement-index"
                return super()._request(method, path, body, **kwargs)

        backend = Replacement(knn="false")
        with self.assertRaisesRegex(RuntimeError, "settings were not preserved"):
            step.create_index(backend, {}, CLUSTER_UUID)
        self.assertEqual([m for m, *_ in backend.calls if m != "GET"], ["PUT"])
        self.assertTrue(backend.exists)

    def test_delete_phase_is_refused_before_contact(self):
        with (
            mock.patch.object(step, "_backend") as connect,
            self.assertRaisesRegex(RuntimeError, "unsupported release upgrade phase"),
        ):
            step._run_phase({}, argparse.Namespace(phase="delete"))
        connect.assert_not_called()

    @staticmethod
    def _node_home(start):
        command = start.call_args.args[0]
        data_argument = next(
            argument for argument in command if argument.startswith("-Epath.data=")
        )
        return Path(data_argument.removeprefix("-Epath.data=")).parent

    def test_cleanup_never_contacts_a_replacement_endpoint(self):
        with tempfile.TemporaryDirectory() as parent:
            with (
                mock.patch.object(subprocess, "Popen") as start,
                mock.patch(
                    __name__ + "._owned_identity", return_value=CLUSTER_UUID
                ) as identify,
            ):
                process = start.return_value
                process.poll.return_value = None
                process.wait.return_value = 0
                with self.assertRaisesRegex(RuntimeError, "injected failure"):
                    with _owned_node(Path(parent), Path("/unused")) as (
                        _,
                        cluster_uuid,
                    ):
                        self.assertEqual(cluster_uuid, CLUSTER_UUID)
                        identify.side_effect = AssertionError(
                            "contacted a replacement during teardown"
                        )
                        raise RuntimeError("injected failure")
                process.terminate.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=45)
                self.assertFalse(self._node_home(start).exists())
                self.assertEqual(list(Path(parent).iterdir()), [])

    def test_failed_private_directory_setup_cleans_before_launch(self):
        with tempfile.TemporaryDirectory() as root:
            outer = Path(root) / "outer"
            outer.mkdir()
            with (
                mock.patch.object(
                    os, "chmod", side_effect=PermissionError("permission refused")
                ) as chmod,
                mock.patch.object(subprocess, "Popen") as start,
                self.assertRaisesRegex(PermissionError, "permission refused"),
            ):
                with _owned_node(outer, Path("/unused")):
                    self.fail("a node with incomplete setup must not start")
            start.assert_not_called()
            home = Path(chmod.call_args.args[0])
            self.assertEqual(home.parent, outer.parent)
            self.assertFalse(home.exists())
            self.assertEqual(list(outer.parent.iterdir()), [outer])

    def test_primary_error_and_retained_directory_survive_combined_failure(self):
        class PrimaryFailure(RuntimeError):
            # BaseException.add_note is not available on Python 3.10.
            add_note = None

        primary = PrimaryFailure("primary failure")
        with tempfile.TemporaryDirectory() as root:
            outer = Path(root) / "outer"
            outer.mkdir()
            with (
                mock.patch.object(subprocess, "Popen") as start,
                mock.patch(__name__ + "._owned_identity", return_value=CLUSTER_UUID),
                self.assertRaises(PrimaryFailure) as raised,
            ):
                process = start.return_value
                process.poll.return_value = None
                process.wait.side_effect = subprocess.TimeoutExpired("opensearch", 15)
                with _owned_node(outer, Path("/unused")):
                    raise primary
            self.assertIs(raised.exception, primary)
            home = self._node_home(start)
            self.assertTrue(home.is_dir())
            self.assertIn(str(home), str(primary.__cause__))

    def test_normal_exit_removes_the_private_node_directory(self):
        with tempfile.TemporaryDirectory() as parent:
            with (
                mock.patch.object(subprocess, "Popen") as start,
                mock.patch(__name__ + "._owned_identity", return_value=CLUSTER_UUID),
            ):
                process = start.return_value
                process.poll.return_value = None
                process.wait.return_value = 0
                with _owned_node(Path(parent), Path("/unused")) as (
                    _,
                    cluster_uuid,
                ):
                    self.assertEqual(cluster_uuid, CLUSTER_UUID)
                process.terminate.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=45)
                self.assertFalse(self._node_home(start).exists())

    def test_confirmed_forced_reap_removes_the_private_node_directory(self):
        with tempfile.TemporaryDirectory() as parent:
            with (
                mock.patch.object(subprocess, "Popen") as start,
                mock.patch(__name__ + "._owned_identity", return_value=CLUSTER_UUID),
            ):
                process = start.return_value
                process.poll.return_value = None
                process.wait.side_effect = [
                    subprocess.TimeoutExpired("opensearch", 45),
                    0,
                ]
                with _owned_node(Path(parent), Path("/unused")) as (
                    _,
                    cluster_uuid,
                ):
                    self.assertEqual(cluster_uuid, CLUSTER_UUID)
                process.terminate.assert_called_once_with()
                process.kill.assert_called_once_with()
                self.assertEqual(process.wait.call_count, 2)
                self.assertFalse(self._node_home(start).exists())

    def test_unconfirmed_exit_retains_data_after_outer_workspace_cleanup(self):
        outer = tempfile.TemporaryDirectory(prefix="released-opensearch-outer-")
        outer_path = Path(outer.name)
        retained = None
        try:
            with (
                mock.patch.object(subprocess, "Popen") as start,
                mock.patch(__name__ + "._owned_identity", return_value=CLUSTER_UUID),
            ):
                process = start.return_value
                process.poll.return_value = None
                process.wait.side_effect = [
                    subprocess.TimeoutExpired("opensearch", 45),
                    subprocess.TimeoutExpired("opensearch", 15),
                ]
                with self.assertRaisesRegex(
                    RuntimeError, "process exit unconfirmed.*data retained at"
                ) as raised:
                    with _owned_node(outer_path, Path("/unused")):
                        pass
                retained = self._node_home(start)
                self.assertIn(str(retained), str(raised.exception))
                self.assertTrue(retained.is_dir())
                self.assertTrue(retained.stat().st_mode & 0o077 == 0)
                self.assertFalse(retained.is_relative_to(outer_path))

            outer.cleanup()
            self.assertTrue(retained.is_dir())
        finally:
            if retained is not None:
                shutil.rmtree(retained, ignore_errors=True)
            outer.cleanup()

    def test_stop_failures_and_wait_interruption_report_retained_data(self):
        failure_cases = (
            ("terminate failure", RuntimeError("terminate failed")),
            ("terminate interruption", KeyboardInterrupt("terminate interrupted")),
            ("kill failure", RuntimeError("kill failed")),
            ("kill interruption", KeyboardInterrupt("kill interrupted")),
            ("wait failure", OSError("wait failed")),
            ("wait interruption", KeyboardInterrupt("wait interrupted")),
        )
        for stage, failure in failure_cases:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as parent:
                with (
                    mock.patch.object(subprocess, "Popen") as start,
                    mock.patch(
                        __name__ + "._owned_identity", return_value=CLUSTER_UUID
                    ),
                ):
                    process = start.return_value
                    process.poll.return_value = None
                    process.wait.side_effect = [
                        subprocess.TimeoutExpired("opensearch", 45),
                        subprocess.TimeoutExpired("opensearch", 15),
                    ]
                    if stage.startswith("terminate"):
                        process.terminate.side_effect = failure
                    elif stage.startswith("kill"):
                        process.kill.side_effect = failure
                    else:
                        process.wait.side_effect = [
                            failure,
                            subprocess.TimeoutExpired("opensearch", 15),
                        ]
                    with self.assertRaisesRegex(
                        RuntimeError, "process exit unconfirmed.*data retained at"
                    ) as raised:
                        with _owned_node(Path(parent), Path("/unused")):
                            pass
                    home = self._node_home(start)
                    self.assertIn(str(home), str(raised.exception))
                    self.assertIs(raised.exception.__cause__, failure)
                    self.assertTrue(home.is_dir())
                    shutil.rmtree(home)

    def test_exit_after_shutdown_error_removes_node_data(self):
        with tempfile.TemporaryDirectory() as parent:
            with (
                mock.patch.object(subprocess, "Popen") as start,
                mock.patch(__name__ + "._owned_identity", return_value=CLUSTER_UUID),
            ):
                process = start.return_value
                process.poll.side_effect = [None, None, None, 0]
                process.wait.side_effect = OSError("wait failed")
                with self.assertRaisesRegex(
                    RuntimeError, "exited after a shutdown error; node data removed"
                ):
                    with _owned_node(Path(parent), Path("/unused")):
                        pass
                self.assertFalse(self._node_home(start).exists())

    def test_bad_settings_leave_disposal_to_the_launcher(self):
        for settings in (
            {"knn.derived_source": {"enabled": "true"}},
            {"knn.derived_source": {}},
            {
                "knn.derived_source": {"enabled": "true"},
                "knn.derived_source.enabled": "false",
            },
            {"number_of_replicas": "1"},
            {"knn": "false"},
        ):
            with self.subTest(settings=settings):
                backend = _CreatingBackend(**settings)
                with self.assertRaisesRegex(
                    RuntimeError, "settings were not preserved"
                ):
                    step.create_index(backend, {}, CLUSTER_UUID)
                self.assertTrue(backend.exists)
                self.assertEqual(
                    [call[0] for call in backend.calls if call[0] != "GET"],
                    ["PUT"],
                )

    def test_failed_seed_verification_sends_no_remote_cleanup(self):
        class BrokenStore:
            def __init__(self, *args):
                pass

            def _mapping(self):
                return {}

            def verify(self):
                raise RuntimeError("seed verification failure")

        backend = _CreatingBackend()
        bindings = {"authority_type": BrokenStore, "batch_type": None}
        with tempfile.TemporaryDirectory() as home:
            manifest = Path(home) / "identity.json"
            with self.assertRaisesRegex(RuntimeError, "seed verification failure"):
                step._seed(bindings, backend, INDEX, CLUSTER_UUID, manifest)
            self.assertTrue(backend.exists)
            self.assertFalse(manifest.exists())
            self.assertEqual([m for m, *_ in backend.calls if m != "GET"], ["PUT"])

    def test_changed_cluster_at_startup_sends_no_index_mutation(self):
        backend = _FakeBackend(cluster_uuid="replacement-cluster-uuid")

        with self.assertRaisesRegex(RuntimeError, "wrong disposable node identity"):
            step.create_index(backend, {}, CLUSTER_UUID)

        self.assertEqual([call[0] for call in backend.calls], ["GET"])
        self.assertEqual(backend.calls[0][1], "/")

    def test_changed_cluster_refuses_ownership(self):
        backend = _FakeBackend(cluster_uuid="replacement-cluster-uuid")
        with self.assertRaisesRegex(RuntimeError, "wrong disposable node identity"):
            step.verify_owned(backend, INDEX, CLUSTER_UUID, INDEX_UUID)
        self.assertEqual([call[0] for call in backend.calls], ["GET"])

    def test_replaced_index_uuid_sends_no_mutation(self):
        backend = _FakeBackend(index_uuid="replacement-index-uuid")

        with self.assertRaisesRegex(RuntimeError, "index identity changed"):
            step.verify_owned(backend, INDEX, CLUSTER_UUID, INDEX_UUID)

        self.assertEqual([call[0] for call in backend.calls], ["GET", "GET"])
        self.assertTrue(
            all(call[0] not in {"PUT", "POST", "DELETE"} for call in backend.calls)
        )

    def test_existing_index_is_not_initialized_or_migrated(self):
        backend = _FakeBackend()

        with self.assertRaisesRegex(
            RuntimeError, "refusing to create over an existing"
        ):
            step.create_index(
                backend, {"properties": {"fixture": {"type": "keyword"}}}, CLUSTER_UUID
            )

        self.assertEqual([call[0] for call in backend.calls], ["GET", "GET"])
        self.assertTrue(all(call[0] != "PUT" for call in backend.calls))


class ReleasedWheelUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = None
        cls.targets = {}
        wheel_root = os.environ.get("PALIMPSEST_RELEASED_WHEELS")
        if not wheel_root:
            return
        cls.workspace = tempfile.TemporaryDirectory(prefix="released-opensearch-")
        cls.addClassCleanup(cls.workspace.cleanup)
        root = Path(cls.workspace.name)
        os.chmod(root, 0o700)
        staged_wheels = root / "wheels"
        staged_wheels.mkdir(mode=0o700)
        targets = root / "targets"
        targets.mkdir(mode=0o700)
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "TMPDIR": str(root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PIP_CONFIG_FILE": os.devnull,
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
        cls.wheel_root = Path(wheel_root)
        for version, digest in PINS.items():
            name = f"palimpsest_memory-{version}-py3-none-any.whl"
            source = cls.wheel_root / f"v{version}" / name
            if not source.is_file() or source.is_symlink():
                raise AssertionError(f"missing regular pinned wheel: {source}")
            raw = source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise AssertionError(f"published wheel hash mismatch for {version}")
            wheel = staged_wheels / name
            wheel.write_bytes(raw)
            os.chmod(wheel, 0o600)
            target = targets / version
            target.mkdir(mode=0o700)
            command = [
                sys.executable,
                "-I",
                "-m",
                "pip",
                "--isolated",
                "install",
                "--no-index",
                "--no-deps",
                "--no-cache-dir",
                "--target",
                str(target),
                str(wheel),
            ]
            process = subprocess.run(
                command,
                cwd=root,
                env=clean_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if process.returncode != 0:
                raise AssertionError(
                    f"offline wheel install failed for {version}: {process.stderr[-2000:]}"
                )
            cls.targets[version] = target

    def _step(
        self, version, phase, *, index=None, port=None, cluster_uuid=None, manifest=None
    ):
        target = self.targets[version]
        root = Path(self.workspace.name)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "TMPDIR": str(root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        command = [
            sys.executable,
            "-IB",
            str(FIXTURE),
            "--target-dir",
            str(target),
            "--expected-version",
            version,
            "--phase",
            phase,
        ]
        if index is not None:
            command.extend(("--index", index))
        if port is not None:
            command.extend(("--port", port))
        if cluster_uuid is not None:
            command.extend(("--cluster-uuid", cluster_uuid))
        if manifest is not None:
            command.extend(("--manifest", str(manifest)))
        process = subprocess.run(
            command,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        self.assertEqual(
            process.returncode,
            0,
            f"{version} {phase} failed\nstdout: {process.stdout[-3000:]}\nstderr: {process.stderr[-3000:]}",
        )
        try:
            result = json.loads(process.stdout)
        except json.JSONDecodeError as exc:
            self.fail(
                f"{version} {phase} emitted non-JSON output: {process.stdout[-3000:]}"
            )
            raise exc
        self.assertEqual(result["version"], version)
        self.assertEqual(result["before"], result["after"])
        self.assertTrue(
            all(
                Path(origin).is_relative_to(target)
                for name, origin in result["before"].items()
                if name != "version"
            )
        )
        return result

    def test_offline_imports_use_each_private_published_wheel(self):
        if not self.targets:
            self.skipTest(
                "set PALIMPSEST_RELEASED_WHEELS to the offline published-wheel directory"
            )
        for version in PINS:
            with self.subTest(version=version):
                self._step(version, "probe")

    def test_opt_in_cross_release_single_writer_upgrade(self):
        if (
            "PALIMPSEST_UPGRADE_OS_PORT" in os.environ
            or "PALIMPSEST_UPGRADE_OS_UUID" in os.environ
        ):
            self.fail(
                "existing OpenSearch endpoints are not supported; use a disposable distribution"
            )
        location = os.environ.get("PALIMPSEST_UPGRADE_OS_HOME")
        if not location:
            self.skipTest(
                "set PALIMPSEST_UPGRADE_OS_HOME to an isolated OpenSearch 3.9.0 distribution"
            )
        self.assertTrue(
            self.targets,
            "PALIMPSEST_RELEASED_WHEELS must point to the pinned offline wheels",
        )
        installation = Path(location).resolve(strict=True)
        binary = (installation / "bin" / "opensearch").resolve(strict=True)
        self.assertTrue(binary.is_file() and binary.is_relative_to(installation))
        with _owned_node(Path(self.workspace.name), binary) as (port, cluster_uuid):
            for previous_version in ("0.20.0", "0.20.1", "0.21.0"):
                with self.subTest(previous=previous_version):
                    index = step.INDEX_PREFIX + uuid.uuid4().hex
                    case = Path(self.workspace.name) / f"case-{index}"
                    case.mkdir(mode=0o700)
                    manifest = case / "identity.json"

                    def run(version, phase, index=index, manifest=manifest):
                        return self._step(
                            version,
                            phase,
                            index=index,
                            port=port,
                            cluster_uuid=cluster_uuid,
                            manifest=manifest,
                        )

                    run(previous_version, "seed")
                    self.assertTrue(manifest.is_file())
                    pinned = json.loads(manifest.read_text(encoding="utf-8"))
                    self.assertEqual(pinned["index"], index)
                    self.assertEqual(pinned["cluster_uuid"], cluster_uuid)
                    self.assertTrue(pinned["index_uuid"])
                    run(previous_version, "verify-prewrite")
                    run("0.22.0", "verify-prewrite")
                    run("0.22.0", "upgrade-write")
                    for version in ("0.22.0", previous_version, "0.22.0"):
                        run(version, "verify-postwrite")
                    self.assertEqual(
                        json.loads(manifest.read_text(encoding="utf-8"))["index_uuid"],
                        pinned["index_uuid"],
                    )


if __name__ == "__main__":
    unittest.main()
