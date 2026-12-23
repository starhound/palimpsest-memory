"""Artifact-derived read-only coherence plan for HTTP, MCP and UI releases."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

SERVICES = ("http", "mcp", "ui")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
MAX_BYTES = 256 * 1024
MAX_STRING = 512
MAX_SOURCE_OUTPUT = 256 * 1024
MAX_IMAGE_OUTPUT = 4 * 1024
MAX_PROVIDER_CONFIG = 1024 * 1024
MAX_TREE_OUTPUT = 16 * 1024 * 1024
MAX_HOST_FILE = 32 * 1024 * 1024
MAX_HOST_TOTAL = 256 * 1024 * 1024
VERSION = "deployment-coherence-v3"
LABELS = (
    "org.opencontainers.image.revision",
    "org.opencontainers.image.version",
    "io.palimpsest.store-schema",
    "io.palimpsest.surface",
)
IMAGE_FORMAT = '{{printf "%s\\t%s\\t%s\\t%s\\t%s\\t%s" .Id (index .Config.Labels "org.opencontainers.image.revision") (index .Config.Labels "org.opencontainers.image.version") (index .Config.Labels "io.palimpsest.store-schema") (index .Config.Labels "io.palimpsest.surface") (json .RepoDigests)}}'
CONTAINER_FORMAT = '{{printf "%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s" .Image .State.Running .Config.Image (index .Config.Labels "org.opencontainers.image.revision") (index .Config.Labels "org.opencontainers.image.version") (index .Config.Labels "io.palimpsest.store-schema") (index .Config.Labels "io.palimpsest.surface")}}'
IMAGE_ROOTS = (
    "palimpsest",
    "adapters",
    "contracts",
    "evaluation",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "Dockerfile",
    ".dockerignore",
)


class ManifestError(ValueError):
    pass


def _text(value, field):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_STRING
        or value.strip() != value
    ):
        raise ManifestError(f"invalid or missing {field}")
    return value


def _run(argv, *, cwd=None, timeout=10, limit=MAX_SOURCE_OUTPUT):
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
            env={"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManifestError(
            "required local source or image evidence is unavailable"
        ) from exc
    if result.returncode or len(result.stdout) > limit:
        raise ManifestError("required local source or image evidence is unavailable")
    return result.stdout


def _git(repository, *args, limit=MAX_SOURCE_OUTPUT):
    try:
        return (
            _run(["git", "-C", str(repository), *args], limit=limit)
            .decode("utf-8", "strict")
            .strip()
        )
    except UnicodeDecodeError as exc:
        raise ManifestError("local Git source evidence is malformed") from exc


def source_identity(repository, commit=None):
    """Derive image-bound source fields from an actual Git commit object."""
    repository = Path(repository).resolve()
    commit = _git(repository, "rev-parse", "--verify", f"{commit or 'HEAD'}^{{commit}}")
    if not HEX40.fullmatch(commit):
        raise ManifestError("source commit identity is unavailable")
    pyproject = _git(repository, "show", f"{commit}:pyproject.toml")
    version_match = re.search(r"(?m)^version\s*=\s*['\"]([^'\"]+)['\"]\s*$", pyproject)
    if version_match is None:
        raise ManifestError("source package version is unavailable")
    # Inspect the requested commit, not the running package: pre-domain images
    # still carry the original schema path. Reject ambiguous source evidence.
    paths = _git(
        repository, "ls-tree", "-r", "--name-only", commit, "--",
        "palimpsest/domains/storage/schema.py", "palimpsest/schema.py",
    ).splitlines()
    if len(paths) != 1:
        raise ManifestError("source Store schema identity is unavailable")
    schema = _git(repository, "show", f"{commit}:{paths[0]}")
    schema_match = re.search(
        r"(?m)^BASELINE\s*=\s*['\"]([0-9a-f]{64})['\"]\s*$", schema
    )
    if schema_match is None:
        raise ManifestError("source Store schema identity is unavailable")
    trees = []
    for name in IMAGE_ROOTS:
        try:
            object_id = _git(repository, "rev-parse", f"{commit}:{name}")
        except ManifestError as exc:
            raise ManifestError("source image-surface identity is unavailable") from exc
        if not re.fullmatch(r"[0-9a-f]{40,64}", object_id):
            raise ManifestError("source image-surface identity is unavailable")
        trees.append([name, object_id])
    surface = hashlib.sha256(
        json.dumps(trees, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()
    return {
        "source_commit": commit,
        "package_version": version_match.group(1),
        "schema_fingerprint": schema_match.group(1),
        "surface_fingerprint": surface,
    }


def _tree_blobs(repository, commit):
    raw = _run(
        [
            "git",
            "-C",
            str(repository),
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            commit,
            "--",
            *IMAGE_ROOTS,
        ],
        limit=MAX_TREE_OUTPUT,
    )
    result = {}
    try:
        records = raw.split(b"\0")
        for record in records:
            if not record:
                continue
            metadata, path_bytes = record.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split()
            path = path_bytes.decode("utf-8", "strict")
            if (
                kind != "blob"
                or mode not in {"100644", "100755"}
                or Path(path).is_absolute()
                or ".." in Path(path).parts
            ):
                raise ValueError
            result[path] = oid
    except (UnicodeDecodeError, ValueError) as exc:
        raise ManifestError("source tree file inventory is unsupported") from exc
    if not result:
        raise ManifestError("source tree file inventory is empty")
    return result


def _file_inventory(root):
    root = Path(root)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ManifestError("host source artifact must be a real directory")
    files = {}
    directories = {"": _stat_identity(info)}
    ignored = {".git", ".venv", "__pycache__"}
    for name in IMAGE_ROOTS:
        path = root / name
        try:
            item = path.lstat()
        except OSError as exc:
            raise ManifestError("host source artifact is incomplete") from exc
        if stat.S_ISDIR(item.st_mode):
            for current, dirs, names in os.walk(path, followlinks=False):
                current_path = Path(current)
                relative_dir = current_path.relative_to(root).as_posix()
                current_info = current_path.lstat()
                if not stat.S_ISDIR(current_info.st_mode):
                    raise ManifestError(
                        "host source artifact contains an unsafe directory"
                    )
                directories[relative_dir] = _stat_identity(current_info)
                kept = []
                for child in dirs:
                    if child in ignored:
                        continue
                    child_path = current_path / child
                    child_info = child_path.lstat()
                    if not stat.S_ISDIR(child_info.st_mode):
                        raise ManifestError("host source artifact contains a symlink")
                    kept.append(child)
                dirs[:] = kept
                for child in names:
                    if child.endswith((".pyc", ".pyo")):
                        continue
                    child_path = current_path / child
                    child_info = child_path.lstat()
                    if not stat.S_ISREG(child_info.st_mode):
                        raise ManifestError("host source artifact contains a non-file")
                    files[child_path.relative_to(root).as_posix()] = _stat_identity(
                        child_info
                    )
        elif stat.S_ISREG(item.st_mode):
            files[name] = _stat_identity(item)
        else:
            raise ManifestError("host source artifact contains an unsafe path")
        if len(files) > 20000:
            raise ManifestError("host source artifact exceeds file limit")
    return files, directories


def _stat_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _blob_oid(path, object_format, expected_info):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ManifestError("host source artifact changed during inspection") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or _stat_identity(before) != expected_info:
            raise ManifestError("host source artifact changed during inspection")
        if before.st_size > MAX_HOST_FILE:
            raise ManifestError("host source artifact file exceeds size limit")
        header = f"blob {before.st_size}\0".encode("ascii")
        digest = hashlib.new(object_format)
        digest.update(header)
        total = 0
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > MAX_HOST_FILE:
                raise ManifestError("host source artifact file exceeds size limit")
            digest.update(block)
        after = os.fstat(fd)
        if _stat_identity(before) != _stat_identity(after) or total != before.st_size:
            raise ManifestError("host source artifact changed during inspection")
        return digest.hexdigest()
    finally:
        os.close(fd)


def _verify_host_tree(repository, root, commit):
    expected = _tree_blobs(repository, commit)
    files, directories = _file_inventory(root)
    if set(files) != set(expected):
        raise ManifestError("host source artifact files do not match the Git commit")
    object_format = _git(repository, "rev-parse", "--show-object-format")
    if object_format not in {"sha1", "sha256"}:
        raise ManifestError("Git object format is unsupported")
    total_size = sum(details[2] for details in files.values())
    if total_size > MAX_HOST_TOTAL:
        raise ManifestError("host source artifact exceeds size limit")
    root = Path(root)
    for relative, object_id in expected.items():
        if _blob_oid(root / relative, object_format, files[relative]) != object_id:
            raise ManifestError(
                "host source artifact files do not match the Git commit"
            )
    for relative, identity in directories.items():
        path = root if not relative else root / relative
        try:
            current = path.lstat()
        except OSError as exc:
            raise ManifestError(
                "host source artifact changed during inspection"
            ) from exc
        if _stat_identity(current) != identity:
            raise ManifestError("host source artifact changed during inspection")
    return source_identity(repository, commit)


def _host_tree_matches(repository, root, commit):
    try:
        return _verify_host_tree(repository, root, commit)
    except OSError as exc:
        raise ManifestError("host source artifact is unavailable") from exc


def _systemd_identity(runtime, unit):
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]{1,128}", unit):
        raise ManifestError("host UI systemd unit name is invalid")
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    try:
        result = subprocess.run(
            [
                runtime,
                "show",
                "--property=ActiveState",
                "--property=MainPID",
                "--",
                unit,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManifestError("host UI systemd process is unavailable") from exc
    if result.returncode or len(result.stdout) > 4096:
        raise ManifestError("host UI systemd process is unavailable")
    try:
        values = {}
        for line in result.stdout.decode("ascii", "strict").splitlines():
            key, separator, value = line.partition("=")
            if not separator or key not in {"ActiveState", "MainPID"} or key in values:
                raise ValueError
            values[key] = value
        if (
            set(values) != {"ActiveState", "MainPID"}
            or values["ActiveState"] != "active"
        ):
            raise ValueError
        if not values["MainPID"].isdecimal():
            raise ValueError
        pid = int(values["MainPID"])
        if pid <= 0 or pid > 2**31 - 1:
            raise ValueError
        return pid
    except (UnicodeDecodeError, ValueError) as exc:
        raise ManifestError("host UI systemd process is unavailable") from exc


def _process_snapshot(proc_root, pid):
    proc = Path(proc_root) / str(pid)
    try:
        raw_stat = (proc / "stat").read_text(encoding="ascii")
        rest = raw_stat.rsplit(")", 1)[1].split()
        start_time = rest[19]
        if not start_time.isdecimal():
            raise ValueError
        command = (proc / "cmdline").read_bytes()
        environment = (proc / "environ").read_bytes()
        executable = os.readlink(proc / "exe")
        cwd = os.readlink(proc / "cwd")
        exe_stat = os.stat(proc / "exe")
    except (OSError, UnicodeDecodeError, IndexError, ValueError) as exc:
        raise ManifestError("host UI process identity is unavailable") from exc
    if (
        len(command) > 32768
        or len(environment) > 2 * 1024 * 1024
        or not command.endswith(b"\0")
    ):
        raise ManifestError("host UI process identity is unsupported")
    argv = command[:-1].split(b"\0")
    argv0 = os.fsdecode(argv[0]) if argv else ""
    try:
        argv0_stat = os.stat(argv0)
    except OSError as exc:
        raise ManifestError("host UI Python executable is unavailable") from exc
    cwd_valid = os.path.isabs(cwd) and not cwd.endswith(" (deleted)")
    expected_script = os.fsencode(os.path.join(cwd, "adapters", "local_ui.py"))
    module_form = len(argv) >= 3 and argv[1:3] == [b"-m", b"adapters.local_ui"]
    script_form = len(argv) >= 2 and argv[1] == expected_script

    overrides = {}
    try:
        for entry in environment.split(b"\0"):
            key, separator, value = entry.partition(b"=")
            if separator and key in {
                b"PYTHONPATH",
                b"PYTHONHOME",
                b"PYTHONUSERBASE",
                b"PYTHONPLATLIBDIR",
            }:
                if key in overrides:
                    raise ValueError
                overrides[key] = value
    except ValueError as exc:
        raise ManifestError(
            "host UI process Python environment is unsupported"
        ) from exc
    if any(
        overrides.get(name)
        for name in (b"PYTHONHOME", b"PYTHONUSERBASE", b"PYTHONPLATLIBDIR")
    ):
        raise ManifestError("host UI process Python environment is unsupported")
    pythonpath = overrides.get(b"PYTHONPATH", b"")
    if any(
        entry and entry != os.fsencode(cwd)
        for entry in pythonpath.split(os.fsencode(os.pathsep))
    ):
        raise ManifestError("host UI process Python environment is unsupported")

    if (
        not argv
        or not Path(os.fsdecode(argv[0])).name.lower().startswith("python")
        or not Path(executable).name.lower().startswith("python")
        or not os.path.isabs(argv0)
        or (argv0_stat.st_dev, argv0_stat.st_ino) != (exe_stat.st_dev, exe_stat.st_ino)
        or not cwd_valid
        or not (module_form or script_form)
    ):
        raise ManifestError(
            "host UI process command or working directory is unsupported"
        )

    return {
        "pid": pid,
        "start_time": start_time,
        "cwd": cwd,
        "executable_identity": _stat_identity(exe_stat)[:2],
        "command": command,
        "environment_fingerprint": hashlib.sha256(environment).hexdigest(),
    }


def _host_ui_identity(
    repository, unit, source_commit, *, systemd_runtime="systemctl", proc_root="/proc"
):
    pid = _systemd_identity(systemd_runtime, unit)
    before = _process_snapshot(proc_root, pid)
    if before["pid"] != pid:
        raise ManifestError("host UI process identity changed")
    identity = _host_tree_matches(repository, before["cwd"], source_commit)
    after_pid = _systemd_identity(systemd_runtime, unit)
    after = _process_snapshot(proc_root, after_pid)
    if pid != after_pid or before != after:
        raise ManifestError("host UI process identity changed during inspection")
    return {**identity, "runtime": "host_systemd", "process_bound": True}


def _provider_fingerprint(path, field):
    if path is None:
        return "none"
    path = _text(path, field)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ManifestError(f"{field} cannot be read safely") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_PROVIDER_CONFIG:
            raise ManifestError(f"{field} must be a regular file within the size limit")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(descriptor, min(65536, MAX_PROVIDER_CONFIG + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PROVIDER_CONFIG:
                raise ManifestError(f"{field} exceeds size limit")
            digest.update(chunk)
        after = os.fstat(descriptor)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ) or total != before.st_size:
            raise ManifestError(f"{field} changed while being read")
        return "sha256:" + digest.hexdigest()
    finally:
        os.close(descriptor)


def _inspect_image(runtime, reference):
    reference = _text(reference, "image_ref")
    if reference.startswith("-") or any(ch.isspace() for ch in reference):
        raise ManifestError("invalid image_ref")
    with tempfile.TemporaryDirectory(prefix="palimpsest-image-inspect-") as home:
        try:
            raw = subprocess.run(
                [runtime, "image", "inspect", "--format", IMAGE_FORMAT, reference],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
                env={
                    "PATH": os.defpath,
                    "HOME": home,
                    "LANG": "C.UTF-8",
                    "LC_ALL": "C.UTF-8",
                },
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManifestError("local image inspection failed") from exc
    if raw.returncode or len(raw.stdout) > MAX_IMAGE_OUTPUT:
        raise ManifestError("local image inspection failed")
    try:
        fields = raw.stdout.decode("utf-8", "strict").strip().split("\t")
    except UnicodeDecodeError as exc:
        raise ManifestError("local image identity is malformed") from exc
    if len(fields) != 6:
        raise ManifestError("local image identity is malformed")
    image_id, source_commit, package_version, schema, surface, raw_repo_digests = fields
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ManifestError("local image digest is unavailable")
    if not HEX40.fullmatch(source_commit):
        raise ManifestError("image source revision label is missing or invalid")
    if (
        not package_version
        or package_version in ("<no value>", "unknown")
        or not HEX64.fullmatch(schema)
        or not HEX64.fullmatch(surface)
    ):
        raise ManifestError("image release identity labels are incomplete")
    try:
        repo_digests = json.loads(raw_repo_digests)
    except json.JSONDecodeError as exc:
        raise ManifestError(
            "local image registry digest metadata is malformed"
        ) from exc
    if repo_digests is None:
        repo_digests = []
    if not isinstance(repo_digests, list) or any(
        not isinstance(value, str) or not re.search(r"@sha256:[0-9a-f]{64}$", value)
        for value in repo_digests
    ):
        raise ManifestError("local image registry digest metadata is malformed")
    return {
        "image_id": image_id,
        "repo_digests": sorted(repo_digests),
        "source_commit": source_commit,
        "package_version": package_version,
        "schema_fingerprint": schema,
        "surface_fingerprint": surface,
    }


def _inspect_container(runtime, reference):
    reference = _text(reference, "container_ref")
    if reference.startswith("-") or any(ch.isspace() for ch in reference):
        raise ManifestError("invalid container_ref")
    with tempfile.TemporaryDirectory(prefix="palimpsest-container-inspect-") as home:
        try:
            raw = subprocess.run(
                [
                    runtime,
                    "container",
                    "inspect",
                    "--format",
                    CONTAINER_FORMAT,
                    reference,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
                env={
                    "PATH": os.defpath,
                    "HOME": home,
                    "LANG": "C.UTF-8",
                    "LC_ALL": "C.UTF-8",
                },
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManifestError("current service container inspection failed") from exc
    if raw.returncode or len(raw.stdout) > MAX_IMAGE_OUTPUT:
        raise ManifestError("current service container inspection failed")
    try:
        fields = raw.stdout.decode("utf-8", "strict").strip().split("\t")
    except UnicodeDecodeError as exc:
        raise ManifestError("current service container identity is malformed") from exc
    if len(fields) != 7:
        raise ManifestError("current service container identity is malformed")
    image_id, running, image_ref, source_commit, package_version, schema, surface = (
        fields
    )
    if running != "true":
        raise ManifestError("current service container is not running")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ManifestError("current service image identity is unavailable")
    if not HEX40.fullmatch(source_commit):
        raise ManifestError("current service image source label is missing or invalid")
    if (
        not image_ref
        or image_ref == "<no value>"
        or not HEX64.fullmatch(schema)
        or not HEX64.fullmatch(surface)
    ):
        raise ManifestError(
            "current service image release identity labels are incomplete"
        )
    return {
        "image_id": image_id,
        "repo_digests": [],
        "image_ref": image_ref,
        "source_commit": source_commit,
        "package_version": package_version,
        "schema_fingerprint": schema,
        "surface_fingerprint": surface,
    }


def plan(
    manifest,
    *,
    runtime="docker",
    systemd_runtime="systemctl",
    proc_root="/proc",
    repository=None,
    inspector=None,
    container_inspector=None,
):
    """Inspect the running engine containers and host UI process against Git."""
    if not isinstance(manifest, dict) or set(manifest) != {
        "schema_version",
        "source_repository",
        "current",
        "target",
    }:
        raise ManifestError(
            "manifest must contain schema_version, source_repository, current and target"
        )
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 3:
        raise ManifestError(
            "unsupported manifest schema_version; version 3 artifact evidence is required"
        )
    repository = Path(
        _text(repository or manifest["source_repository"], "source_repository")
    ).resolve()
    runtime = _text(runtime, "runtime")
    systemd_runtime = _text(systemd_runtime, "systemd_runtime")
    inspected = inspector or (lambda reference: _inspect_image(runtime, reference))
    inspect_container = container_inspector or (
        lambda reference: _inspect_container(runtime, reference)
    )
    current_block, target_block = manifest["current"], manifest["target"]
    if any(
        not isinstance(block, dict) or set(block) != set(SERVICES)
        for block in (current_block, target_block)
    ):
        raise ManifestError("current and target must name exactly http, mcp and ui")

    current_ui_host = (
        isinstance(current_block["ui"], dict)
        and current_block["ui"].get("runtime") == "host_systemd"
    )
    target_ui_host = (
        isinstance(target_block["ui"], dict)
        and target_block["ui"].get("runtime") == "host_artifact"
    )
    host_ui = (
        current_ui_host
        and target_ui_host
        and set(current_block["ui"])
        == {"runtime", "unit", "source_commit", "provider_config_path"}
        and set(target_block["ui"])
        == {"runtime", "artifact_path", "source_commit", "provider_config_path"}
    )

    identities = {"current": {}, "target": {}}
    source_cache = {}
    host_ui_unknown = not host_ui
    host_ui_verified = False
    for side in ("current", "target"):
        block = manifest[side]
        for service in SERVICES:
            item = block[service]
            if service == "ui" and not host_ui:
                identities[side][service] = {
                    "status": "unknown",
                    "runtime": "unsupported",
                    "reason": "Host-managed UI requires process-bound host systemd evidence",
                }
                continue
            if service == "ui":
                runtime_kind = "host_systemd" if side == "current" else "host_artifact"
                try:
                    commit = _text(item["source_commit"], f"{side}.ui.source_commit")
                    provider = _provider_fingerprint(
                        item["provider_config_path"], f"{side}.ui.provider_config_path"
                    )
                    if side == "current":
                        identity = _host_ui_identity(
                            repository,
                            item["unit"],
                            commit,
                            systemd_runtime=systemd_runtime,
                            proc_root=proc_root,
                        )
                    else:
                        artifact = _text(
                            item["artifact_path"], "target.ui.artifact_path"
                        )
                        identity = {
                            **_host_tree_matches(repository, artifact, commit),
                            "runtime": "host_artifact",
                            "artifact_verified": True,
                        }
                except ManifestError:
                    identities[side][service] = {
                        "status": "unknown",
                        "runtime": runtime_kind,
                        "reason": "host UI process or source artifact evidence is unavailable",
                    }
                    host_ui_unknown = True
                    continue
                identities[side][service] = {
                    **identity,
                    "provider_fingerprint": provider,
                }
                continue

            ref_field = "container_ref" if side == "current" else "image_ref"
            if not isinstance(item, dict) or set(item) != {
                ref_field,
                "provider_config_path",
            }:
                raise ManifestError(
                    f"{side}.{service} requires {ref_field} and provider_config_path"
                )
            ref = _text(item[ref_field], f"{side}.{service}.{ref_field}")
            if side == "target" and not (
                re.fullmatch(r"sha256:[0-9a-f]{64}", ref)
                or re.search(r"@sha256:[0-9a-f]{64}$", ref)
            ):
                raise ManifestError(
                    f"target.{service}.image_ref must be an immutable sha256 identity"
                )
            provider = _provider_fingerprint(
                item["provider_config_path"], f"{side}.{service}.provider_config_path"
            )
            image = inspect_container(ref) if side == "current" else inspected(ref)
            commit = image["source_commit"]
            if commit not in source_cache:
                source_cache[commit] = source_identity(repository, commit)
            source = source_cache[commit]
            for field in (
                "source_commit",
                "package_version",
                "schema_fingerprint",
                "surface_fingerprint",
            ):
                if image[field] != source[field]:
                    raise ManifestError(
                        f"{side}.{service} image label disagrees with Git source {field}"
                    )
            identities[side][service] = {
                "image_ref": image["image_ref"] if side == "current" else ref,
                "image_id": image["image_id"],
                "repo_digests": image["repo_digests"],
                **source,
                "provider_fingerprint": provider,
            }

    target = identities["target"]
    target_known = [
        service
        for service in SERVICES
        if isinstance(target.get(service), dict) and "source_commit" in target[service]
    ]
    for field in (
        "source_commit",
        "package_version",
        "schema_fingerprint",
        "surface_fingerprint",
        "provider_fingerprint",
    ):
        if len({target[service][field] for service in target_known}) != 1:
            raise ManifestError(f"target services disagree on {field}")
    compared = (
        "source_commit",
        "package_version",
        "schema_fingerprint",
        "surface_fingerprint",
        "provider_fingerprint",
    )
    changed = []
    for service in SERVICES:
        old, new = identities["current"].get(service), identities["target"].get(service)
        if (
            not isinstance(old, dict)
            or not isinstance(new, dict)
            or "source_commit" not in old
            or "source_commit" not in new
        ):
            continue
        fields = compared + (
            ("image_id",) if "image_id" in old and "image_id" in new else ()
        )
        if any(old.get(field) != new.get(field) for field in fields):
            changed.append(service)
    unknown_services = [
        service
        for service in SERVICES
        if "source_commit" not in identities["current"].get(service, {})
        or "source_commit" not in identities["target"].get(service, {})
    ]
    host_ui_verified = host_ui and "ui" not in unknown_services
    unknown = bool(unknown_services)
    return {
        "version": VERSION,
        "kind": "deployment_coherence_plan",
        "status": "unknown"
        if unknown
        else ("no_change" if not changed else "plan_only"),
        "execution": "not_executed",
        "production_verified": False,
        "changed_services": changed,
        "unknown_services": unknown_services,
        "compatibility": {
            "target_release_contract": "unknown"
            if "ui" in unknown_services
            else "consistent",
            "artifact_source_matches_git": "http_mcp_only"
            if "ui" in unknown_services
            else "all_services",
            "host_ui_process_bound": host_ui_verified,
            "store_schema": "source baseline fingerprint; live database not inspected",
            "provider_configuration": "unknown_for_ui"
            if "ui" in unknown_services
            else "exact named-file fingerprints match across target services",
        },
        "services": {
            service: {
                "current": identities["current"][service],
                "target": identities["target"][service],
            }
            for service in SERVICES
        },
        "evidence": {
            "source": "Git commit trees and verified host source files",
            "engine_image": "running Docker container metadata and immutable target image IDs",
            "host_ui": "systemd MainPID/start/CWD/command rechecked after source sampling",
            "provider": "SHA-256 of explicitly named local configuration files; paths and values omitted",
        },
        "limitations": [
            "host UI evidence binds the expected Python module process to matching installed source and assets; it does not exercise live HTTP behavior",
            "provider fingerprints identify the named configuration bytes but do not test remote availability or credential validity",
            "planning performs no rollout, schema migration, provider activation or mutation",
        ],
    }


def load_manifest(path):
    with Path(path).open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ManifestError("manifest exceeds size limit")
    try:
        decoded = raw.decode("utf-8", errors="strict")

        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ManifestError("duplicate manifest key")
                result[key] = value
            return result

        return json.loads(decoded, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError("manifest must be valid UTF-8 JSON") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only artifact-derived deployment coherence plan"
    )
    parser.add_argument(
        "manifest",
        help="version 3 manifest with Docker HTTP/MCP and process-bound host UI evidence",
    )
    parser.add_argument(
        "--runtime",
        default="docker",
        help="local Docker-compatible executable (default: docker)",
    )
    parser.add_argument(
        "--source-repository",
        help="local Git checkout containing the image source commits",
    )
    args = parser.parse_args(argv)
    try:
        result = plan(
            load_manifest(args.manifest),
            runtime=args.runtime,
            repository=args.source_repository,
        )
    except (OSError, ManifestError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
