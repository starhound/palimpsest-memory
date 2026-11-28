import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from palimpsest.deployment_plan import (
    ManifestError,
    load_manifest,
    plan,
    source_identity,
)

ROOT = Path(__file__).resolve().parents[1]


def manifest(tmp_path, *, target_refs=None, provider_paths=None):
    default_id = "sha256:" + hashlib.sha256(b"image id").hexdigest()
    references = target_refs or {name: default_id for name in ("http", "mcp", "ui")}
    provider_paths = provider_paths or {name: None for name in ("http", "mcp", "ui")}
    current = {
        name: {"container_ref": f"palimpsest-{name}", "provider_config_path": None}
        for name in ("http", "mcp", "ui")
    }
    target = {
        name: {
            "image_ref": references[name],
            "provider_config_path": provider_paths[name],
        }
        for name in ("http", "mcp", "ui")
    }
    return {
        "schema_version": 3,
        "source_repository": str(ROOT),
        "current": current,
        "target": target,
    }


class DeploymentPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.host_count = 0
        self.provider_config = self.root / "provider-config.json"
        self.provider_config.write_text(
            '{"provider":"fixture","credential":"synthetic-secret"}\n'
        )
        identity = source_identity(ROOT)
        self.identity = identity
        self.image_id = "sha256:" + hashlib.sha256(b"image id").hexdigest()
        script = self.root / "docker-inspect-fixture"
        script.write_text(
            "#!/usr/bin/python3\n"
            "import sys\n"
            "ref=sys.argv[-1]\n"
            f"values={identity!r}\n"
            f"image_id={self.image_id!r}\n"
            "if sys.argv[1]=='container':\n"
            " running='false' if ref.endswith(':stopped') else 'true'\n"
            " print('\\t'.join([image_id, running, 'palimpsest:active', values['source_commit'], "
            "values['package_version'], values['schema_fingerprint'], values['surface_fingerprint']]))\n"
            "else:\n"
            " if ref.endswith('"
            + "f" * 64
            + "'): values['surface_fingerprint']='"
            + "f" * 64
            + "'\n"
            " if ref.endswith('" + "e" * 64 + "'): values['package_version']='0.0.0'\n"
            " print('\\t'.join([image_id, values['source_commit'], values['package_version'], "
            "values['schema_fingerprint'], values['surface_fingerprint'], '[]']))\n"
        )
        script.chmod(0o700)
        self.runtime = str(script)
        self.host_source, self.proc_root, self.systemd_runtime = self._host_fixture()

    def make_manifest(self, **kwargs):
        return self._host_topology_manifest(
            self.host_source, manifest(self.root, **kwargs)
        )

    def run_plan(self, value, **kwargs):
        kwargs.setdefault("runtime", self.runtime)
        kwargs.setdefault("systemd_runtime", self.systemd_runtime)
        kwargs.setdefault("proc_root", self.proc_root)
        return plan(value, **kwargs)

    def _host_fixture(
        self,
        *,
        command=None,
        environment=b"PATH=/usr/bin:/bin\0",
        systemd_script=None,
        direct_script=False,
        pythonpath_to_root=False,
    ):
        self.host_count += 1
        source = self.root / f"host-release-{self.host_count}"
        source.mkdir()
        archived = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "archive",
                "--format=tar",
                self.identity["source_commit"],
                "palimpsest",
                "adapters",
                "contracts",
                "evaluation",
                "pyproject.toml",
                "README.md",
                "LICENSE",
                "Dockerfile",
                ".dockerignore",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        with tarfile.open(fileobj=io.BytesIO(archived.stdout), mode="r:") as archive:
            for member in archive.getmembers():
                destination = Path(member.name)
                if (
                    destination.is_absolute()
                    or ".." in destination.parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise AssertionError("unexpected Git archive entry")
            for member in archive.getmembers():
                destination = source / member.name
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as input_stream:
                        destination.write_bytes(input_stream.read())
        if pythonpath_to_root:
            environment = (
                b"PATH=/usr/bin:/bin\0PYTHONPATH=" + os.fsencode(source) + b"\0"
            )
        if command is None:
            python = os.fsencode(os.sys.executable)
            if direct_script:
                command = (
                    python
                    + b"\0"
                    + os.fsencode(source / "adapters" / "local_ui.py")
                    + b"\0"
                )
            else:
                command = python + b"\0-m\0adapters.local_ui\0"
        proc_root = self.root / f"proc-fixture-{self.host_count}"
        process = proc_root / "4242"
        process.mkdir(parents=True)
        fields = " ".join(str(number) for number in range(4, 23))
        (process / "stat").write_text(f"4242 (python3) S {fields}")
        (process / "cmdline").write_bytes(command)
        (process / "environ").write_bytes(environment)
        (process / "exe").symlink_to(Path(os.sys.executable))
        (process / "cwd").symlink_to(source, target_is_directory=True)
        if systemd_script is None:
            systemd_script = self.root / f"systemctl-fixture-{self.host_count}"
            systemd_script.write_text(
                '#!/bin/sh\n[ "$1" = show ] && [ "$4" = -- ] && [ "$5" = palimpsest-ui.service ] || exit 9\nprintf \'ActiveState=active\\nMainPID=4242\\n\'\n'
            )
            systemd_script.chmod(0o700)
        return source, proc_root, str(systemd_script)

    def _host_topology_manifest(self, source, value=None):
        value = value or manifest(self.root)
        commit = self.identity["source_commit"]
        current_provider = value["current"]["ui"].get("provider_config_path")
        target_provider = value["target"]["ui"].get("provider_config_path")
        value["current"]["ui"] = {
            "runtime": "host_systemd",
            "unit": "palimpsest-ui.service",
            "source_commit": commit,
            "provider_config_path": current_provider,
        }
        value["target"]["ui"] = {
            "runtime": "host_artifact",
            "artifact_path": str(source),
            "source_commit": commit,
            "provider_config_path": target_provider,
        }
        return value

    def test_actual_git_and_image_inspection_build_no_change_plan(self):
        result = self.run_plan(self.make_manifest())
        self.assertEqual(result["version"], "deployment-coherence-v3")
        self.assertEqual(result["status"], "no_change")
        self.assertEqual(result["execution"], "not_executed")
        self.assertIs(result["production_verified"], False)
        self.assertEqual(result["changed_services"], [])
        self.assertEqual(set(result["services"]), {"http", "mcp", "ui"})
        self.assertEqual(
            result["services"]["http"]["current"]["source_commit"],
            self.identity["source_commit"],
        )
        self.assertEqual(
            result["services"]["http"]["current"]["image_id"], self.image_id
        )

    def test_engine_image_cannot_stand_in_for_host_ui_evidence(self):
        calls = []

        def image(reference):
            calls.append(("image", reference))
            return {**self.identity, "image_id": self.image_id, "repo_digests": []}

        def container(reference):
            calls.append(("container", reference))
            return {
                **self.identity,
                "image_id": self.image_id,
                "repo_digests": [],
                "image_ref": "palimpsest:active",
            }

        result = plan(
            manifest(self.root),
            runtime=self.runtime,
            inspector=image,
            container_inspector=container,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])
        self.assertFalse(result["compatibility"]["host_ui_process_bound"])
        self.assertEqual(len(calls), 4)
        self.assertNotIn("image_id", result["services"]["ui"]["current"])
        self.assertNotIn("image_id", result["services"]["ui"]["target"])

    def test_actual_engine_and_process_bound_host_ui_topology_can_plan_no_change(self):
        source = self.host_source
        result = self.run_plan(self.make_manifest())
        self.assertEqual(result["status"], "no_change")
        self.assertEqual(result["unknown_services"], [])
        self.assertTrue(result["compatibility"]["host_ui_process_bound"])
        self.assertTrue(result["services"]["ui"]["current"]["process_bound"])
        self.assertTrue(result["services"]["ui"]["target"]["artifact_verified"])
        self.assertNotIn("image_id", result["services"]["ui"]["current"])
        rendered = json.dumps(result)
        self.assertNotIn(str(source), rendered)
        self.assertNotIn("adapters.local_ui", rendered)

    def test_host_ui_requires_system_manager_properties_without_user_scope_fallback(
        self,
    ):
        source, proc_root, _ = self._host_fixture()
        incomplete = self.root / "systemctl-incomplete"
        incomplete.write_text("#!/bin/sh\nprintf 'ActiveState=active\\n'\n")
        incomplete.chmod(0o700)
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=str(incomplete),
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

    def test_host_ui_accepts_verified_direct_script_with_root_pythonpath(self):
        source, proc_root, systemctl = self._host_fixture(
            direct_script=True, pythonpath_to_root=True
        )
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=systemctl,
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "no_change")
        self.assertTrue(result["services"]["ui"]["current"]["process_bound"])

    def test_host_ui_direct_script_must_be_verified_and_pythonpath_confined(self):
        source, proc_root, systemctl = self._host_fixture(
            direct_script=True, pythonpath_to_root=True
        )
        (proc_root / "4242" / "environ").write_bytes(
            b"PATH=/usr/bin:/bin\0PYTHONPATH=" + os.fsencode(source) + b":/tmp/other\0"
        )
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=systemctl,
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

        source, proc_root, systemctl = self._host_fixture(
            command=b"/usr/bin/python3\0/tmp/other/adapters/local_ui.py\0",
            direct_script=True,
        )
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=systemctl,
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

    def test_host_ui_wrong_argv_or_process_restart_makes_whole_plan_unknown(self):
        source, proc_root, systemctl = self._host_fixture(
            command=b"/usr/bin/python3\0-m\0other.module\0"
        )
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=systemctl,
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

    def test_host_ui_import_override_and_pid_reuse_are_unknown(self):
        source, proc_root, systemctl = self._host_fixture(
            environment=b"PATH=/usr/bin:/bin\0PYTHONPATH=/tmp/other\0"
        )
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=systemctl,
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

        source, proc_root, _ = self._host_fixture()
        stat_file = proc_root / "4242" / "stat"
        counter = self.root / "systemctl-count-start"
        systemctl = self.root / "systemctl-start-changed"
        changed = " ".join(str(number) for number in range(4, 22)) + " 999"
        systemctl.write_text(
            "#!/bin/sh\n"
            f"count=$(cat '{counter}' 2>/dev/null || printf 0)\n"
            'if [ "$count" = 0 ]; then printf 1 > \''
            + str(counter)
            + "'; printf 'ActiveState=active\\nMainPID=4242\\n'; "
            "else printf '4242 (python3) S "
            + changed
            + "\\n' > '"
            + str(stat_file)
            + "'; "
            "printf 'ActiveState=active\\nMainPID=4242\\n'; fi\n"
        )
        systemctl.chmod(0o700)
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=str(systemctl),
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])
        self.assertEqual(result["changed_services"], [])
        self.assertNotIn("image_id", result["services"]["ui"]["current"])

        source, proc_root, _ = self._host_fixture()
        changing = self.root / "systemctl-changing"
        counter = self.root / "systemctl-count"
        changing.write_text(
            "#!/bin/sh\n"
            f"count=$(cat '{counter}' 2>/dev/null || printf 0)\n"
            'if [ "$count" = 0 ]; then printf 1 > \''
            + str(counter)
            + "'; printf 'ActiveState=active\\nMainPID=4242\\n'; "
            "else printf 'ActiveState=active\\nMainPID=4243\\n'; fi\n"
        )
        changing.chmod(0o700)
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=str(changing),
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

    def test_host_target_source_files_must_match_labeled_candidate_commit(self):
        source, proc_root, systemctl = self._host_fixture()
        (source / "adapters" / "local_ui.js").write_text("stale cached UI bundle")
        result = plan(
            self._host_topology_manifest(source),
            runtime=self.runtime,
            systemd_runtime=systemctl,
            proc_root=proc_root,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

    def test_image_change_is_plan_only_and_lists_exact_service(self):
        refs = {
            name: "sha256:" + hashlib.sha256(b"image id").hexdigest()
            for name in ("http", "mcp", "ui")
        }
        refs["mcp"] = "sha256:" + "1" * 64
        value = self.make_manifest(target_refs=refs)

        def inspect(reference):
            identity = dict(self.identity)
            if reference.endswith("1" * 64):
                identity["image_id"] = (
                    "sha256:" + hashlib.sha256(b"new image").hexdigest()
                )
            else:
                identity["image_id"] = self.image_id
            return {**identity, "repo_digests": []}

        result = self.run_plan(
            value,
            inspector=inspect,
            container_inspector=lambda _reference: {
                **self.identity,
                "image_id": self.image_id,
                "repo_digests": [],
                "image_ref": "palimpsest:active",
            },
        )
        self.assertEqual(result["status"], "plan_only")
        self.assertEqual(result["execution"], "not_executed")
        self.assertEqual(result["changed_services"], ["mcp"])

    def test_rejects_stale_cached_mcp_adapter_surface_label_against_git_source(self):
        refs = {
            name: "sha256:" + hashlib.sha256(b"image id").hexdigest()
            for name in ("http", "mcp", "ui")
        }
        refs["mcp"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ManifestError, "surface_fingerprint"):
            self.run_plan(self.make_manifest(target_refs=refs), runtime=self.runtime)

    def test_rejects_image_package_version_skew_against_git_source(self):
        refs = {
            name: "sha256:" + hashlib.sha256(b"image id").hexdigest()
            for name in ("http", "mcp", "ui")
        }
        refs["http"] = "sha256:" + "e" * 64
        with self.assertRaisesRegex(ManifestError, "package_version"):
            self.run_plan(self.make_manifest(target_refs=refs), runtime=self.runtime)

    def test_rejects_mutable_target_tag_and_stopped_current_container(self):
        refs = {
            name: "sha256:" + hashlib.sha256(b"image id").hexdigest()
            for name in ("http", "mcp", "ui")
        }
        refs["mcp"] = "palimpsest:mutable-ui-tag"
        with self.assertRaisesRegex(ManifestError, "immutable sha256"):
            self.run_plan(self.make_manifest(target_refs=refs), runtime=self.runtime)
        value = self.make_manifest()
        stopped = self.root / "systemctl-stopped"
        stopped.write_text("#!/bin/sh\nprintf 'ActiveState=inactive\\nMainPID=0\\n'\n")
        stopped.chmod(0o700)
        result = self.run_plan(value, systemd_runtime=str(stopped))
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["unknown_services"], ["ui"])

    def test_rejects_target_provider_configuration_skew(self):
        provider_paths = {name: None for name in ("http", "mcp", "ui")}
        provider_paths["mcp"] = str(self.provider_config)
        with self.assertRaisesRegex(ManifestError, "provider_fingerprint"):
            self.run_plan(
                self.make_manifest(provider_paths=provider_paths),
                inspector=lambda _ref: {
                    **self.identity,
                    "image_id": self.image_id,
                    "repo_digests": [],
                },
                container_inspector=lambda _ref: {
                    **self.identity,
                    "image_id": self.image_id,
                    "repo_digests": [],
                    "image_ref": "palimpsest:active",
                },
            )

    def test_provider_configuration_is_hashed_without_returning_path_or_values(self):
        provider_paths = {
            name: str(self.provider_config) for name in ("http", "mcp", "ui")
        }
        result = self.run_plan(
            self.make_manifest(provider_paths=provider_paths),
            inspector=lambda _ref: {
                **self.identity,
                "image_id": self.image_id,
                "repo_digests": [],
            },
            container_inspector=lambda _ref: {
                **self.identity,
                "image_id": self.image_id,
                "repo_digests": [],
                "image_ref": "palimpsest:active",
            },
        )
        rendered = json.dumps(result)
        self.assertNotIn("synthetic-secret", rendered)
        self.assertNotIn(str(self.provider_config), rendered)
        self.assertTrue(
            result["services"]["http"]["target"]["provider_fingerprint"].startswith(
                "sha256:"
            )
        )

    def test_provider_config_symlink_is_refused(self):
        link = self.root / "provider-link.json"
        link.symlink_to(self.provider_config)
        paths = {name: None for name in ("http", "mcp", "ui")}
        paths["http"] = str(link)
        with self.assertRaisesRegex(ManifestError, "cannot be read safely"):
            self.run_plan(
                self.make_manifest(provider_paths=paths), runtime=self.runtime
            )

    def test_missing_image_labels_and_runtime_errors_fail_closed(self):
        with self.assertRaises(ManifestError):
            self.run_plan(
                self.make_manifest(),
                inspector=lambda _ref: {
                    **self.identity,
                    "image_id": self.image_id,
                    "repo_digests": [],
                    "source_commit": "unknown",
                },
                container_inspector=lambda _ref: {
                    **self.identity,
                    "image_id": self.image_id,
                    "repo_digests": [],
                    "image_ref": "palimpsest:active",
                },
            )
        broken = self.root / "broken-runtime"
        broken.write_text("#!/bin/sh\nexit 1\n")
        broken.chmod(0o700)
        with self.assertRaisesRegex(ManifestError, "inspection failed"):
            self.run_plan(self.make_manifest(), runtime=str(broken))

    def test_schema_v2_assertion_manifest_is_refused(self):
        value = manifest(self.root)
        value["schema_version"] = 2
        with self.assertRaisesRegex(ManifestError, "version 3 artifact evidence"):
            plan(value, runtime=self.runtime)

    def test_bounded_duplicate_free_strict_utf8_manifest_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_bytes(b" " * (256 * 1024 + 1))
            with self.assertRaisesRegex(ManifestError, "size limit"):
                load_manifest(path)
            path.write_bytes(b'{"schema_version":3,"schema_version":3}')
            with self.assertRaisesRegex(ManifestError, "duplicate"):
                load_manifest(path)
            path.write_bytes('{"schema_version": 3}'.encode("utf-16"))
            with self.assertRaisesRegex(ManifestError, "UTF-8 JSON"):
                load_manifest(path)


if __name__ == "__main__":
    unittest.main()
