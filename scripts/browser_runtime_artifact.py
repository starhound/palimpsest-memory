"""Build, verify and safely install an attested rootless browser runtime bundle."""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zlib
from collections import deque
from pathlib import Path, PurePosixPath

_FORMAT = "palimpsest-browser-runtime-v1"
_MAX_ARCHIVE = 512 * 1024 * 1024
_MAX_EXPANDED = 1024 * 1024 * 1024
_MAX_MEMBERS = 100_000
_MAX_SYMLINK_EXPANSIONS = 40
_MAX_SYMLINK_TARGET_TOKENS = 1024
_MAX_SYMLINK_TARGET_BYTES = 4096
_MAX_MANIFEST = 8 * 1024 * 1024
_MAX_TAR_OVERHEAD = 64 * 1024 * 1024
_MAX_TAR_STREAM = _MAX_EXPANDED + _MAX_TAR_OVERHEAD
_MAX_EXTENDED_HEADER = 1024 * 1024
_PLAYWRIGHT_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
_PACKAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}$")
_PACKAGE_LIST = Path(__file__).resolve().parent / "browser-runtime-packages.txt"
_ARTIFACT_TOOL = Path(__file__).resolve()
_PRODUCER_WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/browser-runtime.yml"
_BROWSER_LOCK = Path(__file__).resolve().parents[1] / "ui/package-lock.json"
_TRUST_CONFIG = Path(__file__).resolve().parent / "browser-runtime-trust.json"
_WORKFLOW_PATH = ".github/workflows/browser-runtime.yml"
_TRUST_FORMAT = "palimpsest-browser-runtime-trust-v1"
_SIGNATURE_FORMAT = "palimpsest-browser-runtime-signature-v1"
_GIT_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ArtifactError(ValueError):
    """The bundle is malformed, incompatible, or unsafe to install."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_trust_config(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024:
        raise ArtifactError("browser runtime trust configuration is missing or unsafe")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArtifactError("browser runtime trust configuration is malformed") from exc
    if (
        not isinstance(config, dict)
        or set(config) != {"format", "mode", "active_key", "revoked_key_ids"}
        or config.get("format") != _TRUST_FORMAT
    ):
        raise ArtifactError("browser runtime trust configuration format is unsupported")
    if config.get("mode") not in {"native", "operator-key"}:
        raise ArtifactError("browser runtime trust mode is unknown")
    revoked = config.get("revoked_key_ids")
    if not isinstance(revoked, list) or any(
        not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in revoked
    ):
        raise ArtifactError("browser runtime revoked key list is malformed")
    active = config.get("active_key")
    if config["mode"] == "native":
        if active is not None:
            raise ArtifactError("native trust mode must not activate an operator key")
    else:
        if not isinstance(active, dict) or set(active) != {"key_id", "public_key_pem"}:
            raise ArtifactError("operator trust mode has no exact pinned public key")
        key_id, public_key = active.get("key_id"), active.get("public_key_pem")
        if (
            not isinstance(key_id, str)
            or not _SHA256_RE.fullmatch(key_id)
            or not isinstance(public_key, str)
            or len(public_key.encode("utf-8")) > 8192
            or "-----BEGIN PUBLIC KEY-----" not in public_key
            or "-----END PUBLIC KEY-----" not in public_key
        ):
            raise ArtifactError("operator public key configuration is malformed")
        pem_lines = public_key.strip().splitlines()
        if (
            len(pem_lines) < 3
            or pem_lines[0].strip() != "-----BEGIN PUBLIC KEY-----"
            or pem_lines[-1].strip() != "-----END PUBLIC KEY-----"
        ):
            raise ArtifactError("operator public key must be an Ed25519 public key")
        try:
            der = base64.b64decode(
                "".join(line.strip() for line in pem_lines[1:-1]), validate=True
            )
        except (ValueError, binascii.Error) as exc:
            raise ArtifactError("operator public key must be an Ed25519 public key") from exc
        # RFC 8410 SubjectPublicKeyInfo for Ed25519: fixed algorithm OID + 32-byte key.
        if len(der) != 44 or der[:12] != bytes.fromhex("302a300506032b6570032100"):
            raise ArtifactError("operator public key must be an Ed25519 public key")
        if _sha256(public_key.strip().encode("utf-8")) != key_id:
            raise ArtifactError(
                "operator key identifier does not match the pinned public key"
            )
        if key_id in revoked:
            raise ArtifactError("operator signing key is revoked")
    return config


def _canonical_json(value: dict) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("ascii")


class _BoundedTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        extension_types = {
            tarfile.GNUTYPE_LONGNAME,
            tarfile.GNUTYPE_LONGLINK,
            tarfile.XHDTYPE,
            tarfile.XGLTYPE,
            getattr(tarfile, "SOLARIS_XHDTYPE", b"X"),
        }
        allowed_types = {
            tarfile.REGTYPE,
            tarfile.AREGTYPE,
            tarfile.DIRTYPE,
            tarfile.SYMTYPE,
            *extension_types,
        }
        if self.type not in allowed_types:
            raise ArtifactError("artifact contains an unsupported archive entry")
        if self.size < 0:
            raise ArtifactError("artifact has an invalid size")
        if self.type in extension_types and self.size > _MAX_EXTENDED_HEADER:
            raise ArtifactError("artifact extended header exceeds size bound")
        if self.type not in extension_types and self.size > _MAX_EXPANDED:
            raise ArtifactError("artifact member exceeds size bound")
        return super()._proc_member(archive)

    def _proc_pax(self, archive):
        if self.size > _MAX_EXTENDED_HEADER:
            raise ArtifactError("artifact PAX header exceeds size bound")
        return super()._proc_pax(archive)

    def _proc_gnulong(self, archive):
        if self.size > _MAX_EXTENDED_HEADER:
            raise ArtifactError("artifact GNU extended header exceeds size bound")
        return super()._proc_gnulong(archive)


def _check_archive_file(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ArtifactError("artifact is missing or unreadable") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_ARCHIVE:
        raise ArtifactError("artifact is missing, unsafe, or exceeds compressed size bound")
    return info


def _read_regular_file(path: Path, limit: int, *, exact_size: int | None = None) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ArtifactError("evidence file is missing or unsafe") from exc
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ArtifactError("evidence file is unsafe or oversized")
        if exact_size is not None and info.st_size != exact_size:
            raise ArtifactError("evidence file has an invalid size")
        content = stream.read(limit + 1)
    if len(content) > limit or (exact_size is not None and len(content) != exact_size):
        raise ArtifactError("evidence file has an invalid size")
    return content


@contextlib.contextmanager
def _bounded_tar_snapshot(path: Path):
    """Decompress to a capped spool, scan bounded headers, then expose random access."""
    _check_archive_file(path)
    try:
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as spool:
            with gzip.open(path, "rb") as source:
                total = 0
                while True:
                    block = source.read(min(1024 * 1024, _MAX_TAR_STREAM - total + 1))
                    if not block:
                        break
                    total += len(block)
                    if total > _MAX_TAR_STREAM:
                        raise ArtifactError("artifact decompressed stream exceeds size bound")
                    spool.write(block)
            spool.seek(0)
            with tarfile.open(fileobj=spool, mode="r|", tarinfo=_BoundedTarInfo) as streamed:
                count = 0
                expanded = 0
                for member in streamed:
                    count += 1
                    if count > _MAX_MEMBERS:
                        raise ArtifactError("artifact member count exceeds bound")
                    if member.size < 0:
                        raise ArtifactError("artifact has an invalid size")
                    expanded += member.size
                    if expanded > _MAX_EXPANDED:
                        raise ArtifactError("artifact expansion exceeds size bound")
            spool.seek(0)
            with tarfile.open(fileobj=spool, mode="r:", tarinfo=_BoundedTarInfo) as archive:
                yield archive
    except ArtifactError:
        raise
    except (OSError, gzip.BadGzipFile, EOFError, tarfile.TarError, zlib.error) as exc:
        raise ArtifactError("artifact could not be parsed safely") from exc


def _manifest_bytes(archive_path: Path) -> bytes:
    try:
        with _bounded_tar_snapshot(archive_path) as archive:
            matches = [
                member
                for member in archive.getmembers()
                if member.name == "manifest.json"
            ]
            if (
                len(matches) != 1
                or not matches[0].isfile()
                or matches[0].size > _MAX_MANIFEST
            ):
                raise ArtifactError(
                    "artifact manifest is missing, duplicated, or oversized"
                )
            stream = archive.extractfile(matches[0])
            if stream is None:
                raise ArtifactError("artifact manifest cannot be read")
            data = stream.read(_MAX_MANIFEST + 1)
            if len(data) > _MAX_MANIFEST:
                raise ArtifactError("artifact manifest is oversized")
            return data
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise ArtifactError("artifact manifest could not be read") from exc


def _openssl(argv: list[str]) -> bytes:
    try:
        completed = subprocess.run(argv, check=False, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ArtifactError("OpenSSL Ed25519 support is unavailable") from exc
    if completed.returncode:
        raise ArtifactError("Ed25519 signature operation failed")
    return completed.stdout


def _producer_metadata() -> dict:
    commit = os.environ.get("GITHUB_SHA", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    ref = os.environ.get("GITHUB_REF", "")
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if (
        not _GIT_COMMIT_RE.fullmatch(commit)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
        or workflow_ref != f"{repo}/{_WORKFLOW_PATH}@refs/heads/main"
        or not run_id.isdigit()
        or int(run_id) <= 0
        or not attempt.isdigit()
        or int(attempt) <= 0
        or ref != "refs/heads/main"
        or event not in {"push", "workflow_dispatch"}
    ):
        raise ArtifactError(
            "signing is restricted to an identified successful-main producer run"
        )
    return {
        "repository": repo,
        "producer_commit": commit,
        "workflow_path": _WORKFLOW_PATH,
        "workflow_ref": workflow_ref,
        "run_id": int(run_id),
        "run_attempt": int(attempt),
        "ref": ref,
        "event": event,
    }


def sign_archive(
    archive_path: Path,
    envelope_path: Path,
    signature_path: Path,
    *,
    expected: dict,
    trust_config: Path,
    private_key: Path,
) -> dict:
    config = _load_trust_config(trust_config)
    if config["mode"] != "operator-key":
        raise ArtifactError(
            "operator signing is not explicitly selected by pinned trust configuration"
        )
    if (
        private_key.is_symlink()
        or not private_key.is_file()
        or private_key.stat().st_size > 16 * 1024
        or stat.S_IMODE(private_key.stat().st_mode) & 0o077
    ):
        raise ArtifactError("operator private key file is unsafe")
    active = config["active_key"]
    metadata = _producer_metadata()
    manifest = validate_archive(archive_path, expected)
    if manifest.get("producer_commit") != metadata["producer_commit"]:
        raise ArtifactError(
            "archive producer commit differs from trusted workflow context"
        )
    manifest_raw = _manifest_bytes(archive_path)
    envelope = {
        "format": _SIGNATURE_FORMAT,
        "archive_sha256": _file_sha256(archive_path),
        "manifest_sha256": _sha256(manifest_raw),
        "producer_commit": metadata["producer_commit"],
        "workflow_path": metadata["workflow_path"],
        "workflow_ref": metadata["workflow_ref"],
        "repository": metadata["repository"],
        "run_id": metadata["run_id"],
        "run_attempt": metadata["run_attempt"],
        "ref": metadata["ref"],
        "event": metadata["event"],
        "input_sha256": manifest["compatibility"]["input_sha256"],
        "key_id": active["key_id"],
    }
    envelope_raw = _canonical_json(envelope)
    if (
        envelope_path.exists()
        or envelope_path.is_symlink()
        or signature_path.exists()
        or signature_path.is_symlink()
    ):
        raise ArtifactError("refusing to overwrite signature outputs")
    envelope_path.parent.mkdir(parents=True, exist_ok=True)
    signature_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="browser-runtime-sign-") as temporary:
        public_path = Path(temporary) / "derived-public.pem"
        derived = _openssl(
            [
                "openssl",
                "pkey",
                "-in",
                str(private_key),
                "-pubout",
                "-out",
                str(public_path),
            ]
        )
        del derived
        pinned = active["public_key_pem"].strip().encode("utf-8")
        if public_path.read_bytes().strip() != pinned:
            raise ArtifactError(
                "operator private key does not match the pinned public key"
            )
        message_path = Path(temporary) / "envelope.json"
        signature_temp = Path(temporary) / "envelope.sig"
        message_path.write_bytes(envelope_raw)
        _openssl(
            [
                "openssl",
                "pkeyutl",
                "-sign",
                "-rawin",
                "-inkey",
                str(private_key),
                "-in",
                str(message_path),
                "-out",
                str(signature_temp),
            ]
        )
        envelope_path.write_bytes(envelope_raw)
        os.chmod(envelope_path, 0o600)
        signature_path.write_bytes(signature_temp.read_bytes())
        os.chmod(signature_path, 0o600)
    return envelope


def _validate_run_metadata(
    run_metadata: object, repository: str, expected_run_id: int | None = None
) -> dict:
    metadata_required = {
        "id",
        "run_attempt",
        "head_sha",
        "head_branch",
        "path",
        "event",
        "status",
        "conclusion",
        "repository",
    }
    if not isinstance(run_metadata, dict) or not metadata_required.issubset(
        run_metadata
    ):
        raise ArtifactError("trusted workflow run metadata is incomplete")
    if (
        isinstance(run_metadata.get("id"), bool)
        or not isinstance(run_metadata.get("id"), int)
        or run_metadata.get("id", 0) <= 0
        or isinstance(run_metadata.get("run_attempt"), bool)
        or not isinstance(run_metadata.get("run_attempt"), int)
        or run_metadata.get("run_attempt", 0) <= 0
    ):
        raise ArtifactError("trusted workflow run identity is malformed")
    repository_metadata = run_metadata.get("repository")
    if (
        not isinstance(repository_metadata, dict)
        or repository_metadata.get("full_name") != repository
    ):
        raise ArtifactError("trusted workflow run belongs to a different repository")
    metadata_path = run_metadata.get("path")
    path_part, separator, ref_part = (
        metadata_path.partition("@")
        if isinstance(metadata_path, str)
        else ("", "", "")
    )
    if (
        run_metadata.get("status") != "completed"
        or run_metadata.get("conclusion") != "success"
        or run_metadata.get("head_branch") != "main"
        or run_metadata.get("event") not in {"push", "workflow_dispatch"}
        or path_part != _WORKFLOW_PATH
        or (separator and ref_part not in {"main", "refs/heads/main"})
        or not _GIT_COMMIT_RE.fullmatch(str(run_metadata.get("head_sha", "")))
        or (expected_run_id is not None and run_metadata.get("id") != expected_run_id)
    ):
        raise ArtifactError("workflow run is not a successful trusted main producer")
    return run_metadata


def _load_run_metadata(
    path: Path, repository: str, expected_run_id: int | None = None
) -> dict:
    try:
        raw = _read_regular_file(path, 64 * 1024)
        value = json.loads(raw.decode("utf-8"))
    except ArtifactError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArtifactError("trusted workflow run metadata is malformed") from exc
    return _validate_run_metadata(value, repository, expected_run_id)


def verify_signed_archive(
    archive_path: Path,
    envelope_path: Path,
    signature_path: Path,
    *,
    expected: dict,
    trust_config: Path,
    run_metadata_path: Path,
    repository: str,
    expected_run_id: int | None = None,
) -> dict:
    config = _load_trust_config(trust_config)
    if config["mode"] != "operator-key":
        raise ArtifactError(
            "operator signature is not selected by pinned trust configuration"
        )
    active = config["active_key"]
    try:
        envelope_raw = _read_regular_file(envelope_path, 16 * 1024)
        signature_raw = _read_regular_file(signature_path, 64, exact_size=64)
        envelope = json.loads(envelope_raw.decode("ascii"))
    except ArtifactError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArtifactError("operator signature evidence is malformed") from exc
    run_metadata = _load_run_metadata(
        run_metadata_path, repository, expected_run_id
    )
    required = {
        "format",
        "archive_sha256",
        "manifest_sha256",
        "producer_commit",
        "workflow_path",
        "workflow_ref",
        "repository",
        "run_id",
        "run_attempt",
        "ref",
        "event",
        "input_sha256",
        "key_id",
    }
    if (
        not isinstance(envelope, dict)
        or set(envelope) != required
        or envelope_raw != _canonical_json(envelope)
    ):
        raise ArtifactError(
            "operator signature envelope is not canonical or has unknown fields"
        )
    if (
        envelope.get("format") != _SIGNATURE_FORMAT
        or envelope.get("key_id") != active["key_id"]
        or isinstance(envelope.get("run_id"), bool)
        or not isinstance(envelope.get("run_id"), int)
        or envelope.get("run_id", 0) <= 0
        or isinstance(envelope.get("run_attempt"), bool)
        or not isinstance(envelope.get("run_attempt"), int)
        or envelope.get("run_attempt", 0) <= 0
    ):
        raise ArtifactError("operator signature key or format is not trusted")
    if (
        envelope.get("repository") != repository
        or run_metadata.get("id") != envelope.get("run_id")
        or run_metadata.get("run_attempt") != envelope.get("run_attempt")
        or run_metadata.get("head_sha") != envelope.get("producer_commit")
        or run_metadata.get("event") != envelope.get("event")
        or envelope.get("ref") != "refs/heads/main"
        or envelope.get("workflow_path") != _WORKFLOW_PATH
        or envelope.get("workflow_ref")
        != f"{repository}/{_WORKFLOW_PATH}@refs/heads/main"
        or not _GIT_COMMIT_RE.fullmatch(str(envelope.get("producer_commit", "")))
        or not _SHA256_RE.fullmatch(str(envelope.get("archive_sha256", "")))
        or not _SHA256_RE.fullmatch(str(envelope.get("manifest_sha256", "")))
        or not _SHA256_RE.fullmatch(str(envelope.get("input_sha256", "")))
    ):
        raise ArtifactError(
            "signed producer metadata does not match the successful workflow run"
        )
    with tempfile.TemporaryDirectory(prefix="browser-runtime-verify-") as temporary:
        public_path = Path(temporary) / "pinned-public.pem"
        message_path = Path(temporary) / "envelope.json"
        signature_temp = Path(temporary) / "envelope.sig"
        public_path.write_text(active["public_key_pem"], encoding="utf-8")
        message_path.write_bytes(envelope_raw)
        signature_temp.write_bytes(signature_raw)
        _openssl(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(public_path),
                "-rawin",
                "-in",
                str(message_path),
                "-sigfile",
                str(signature_temp),
            ]
        )
    _check_archive_file(archive_path)
    if _file_sha256(archive_path) != envelope["archive_sha256"]:
        raise ArtifactError("signed archive hash does not match")
    manifest_raw = _manifest_bytes(archive_path)
    if _sha256(manifest_raw) != envelope["manifest_sha256"]:
        raise ArtifactError("signed manifest hash does not match")
    manifest = validate_archive(archive_path, expected)
    if (
        manifest.get("producer_commit") != envelope["producer_commit"]
        or manifest.get("compatibility", {}).get("input_sha256")
        != envelope["input_sha256"]
    ):
        raise ArtifactError(
            "signed input or producer identity does not match archive contents"
        )
    return manifest



def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_rel(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ArtifactError("archive contains an unsafe path")
    return path


def _safe_symlink(name: str, target: str) -> None:
    path = _safe_rel(name)
    link = PurePosixPath(target)
    if (
        link.is_absolute()
        or not target
        or "\x00" in target
        or "\\" in target
        or len(target.encode("utf-8", errors="surrogatepass")) > _MAX_SYMLINK_TARGET_BYTES
        or any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in target)
    ):
        raise ArtifactError("archive contains an unsafe symlink")
    resolved = PurePosixPath(posixpath.normpath(posixpath.join(str(path.parent), target)))
    if resolved.parts[:2] != ("runtime", "libroot"):
        raise ArtifactError("archive symlink escapes the runtime library root")


def _normalized_member_name(member: tarfile.TarInfo) -> str:
    name = member.name
    if member.isdir() and name.endswith("/"):
        name = name[:-1]
    if (
        not name
        or name.endswith("/")
        or "\\" in name
        or "\x00" in name
        or any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in name)
    ):
        raise ArtifactError("artifact contains an ambiguous archive member path")
    normalized = _safe_rel(name).as_posix()
    if normalized != name:
        raise ArtifactError("artifact contains an ambiguous archive member path")
    return normalized


def _resolve_virtual_symlink(
    name: str, target: str, symlinks: dict[str, str], member_kinds: dict[str, str]
) -> str:
    """Resolve archive-local links without consulting the host filesystem."""
    root_parts = ("runtime", "libroot")
    resolved = list(PurePosixPath(name).parent.parts)
    if tuple(resolved[:2]) != root_parts:
        raise ArtifactError("archive symlink is outside the runtime library root")
    pending = deque(target.split("/"))
    expansions = 0
    tokens = 0
    while pending:
        tokens += 1
        if tokens > _MAX_SYMLINK_TARGET_TOKENS:
            raise ArtifactError("archive symlink chain exceeds its resolution bound")
        part = pending.popleft()
        if part in {"", "."}:
            continue
        if part == "..":
            if len(resolved) <= len(root_parts):
                raise ArtifactError("archive symlink chain escapes the runtime library root")
            resolved.pop()
            continue
        resolved.append(part)
        if tuple(resolved[:2]) != root_parts:
            raise ArtifactError("archive symlink chain escapes the runtime library root")
        candidate = PurePosixPath(*resolved).as_posix()
        kind = member_kinds.get(candidate)
        if kind == "symlink":
            expansions += 1
            if expansions > _MAX_SYMLINK_EXPANSIONS:
                raise ArtifactError("archive symlink chain exceeds its expansion bound")
            resolved.pop()
            next_parts = symlinks[candidate].split("/")
            if tokens + len(next_parts) + len(pending) > _MAX_SYMLINK_TARGET_TOKENS:
                raise ArtifactError("archive symlink chain exceeds its resolution bound")
            pending.extendleft(reversed(next_parts))
        elif kind == "file" and pending:
            raise ArtifactError("archive symlink chain traverses a non-directory file")
    return PurePosixPath(*resolved).as_posix()


def _reject_symlink_ancestors(members: dict[str, tarfile.TarInfo]) -> None:
    for name in members:
        parent = PurePosixPath(name).parent
        while parent.parts[:2] == ("runtime", "libroot"):
            ancestor = members.get(parent.as_posix())
            if ancestor is not None and ancestor.issym():
                raise ArtifactError("archive member has a symlink ancestor")
            parent = parent.parent


def _assert_no_symlink_parents(root: Path, target: Path) -> None:
    relative_parent = target.parent.relative_to(root)
    current = root
    for part in relative_parent.parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise ArtifactError("runtime install path has a symlink ancestor")


def _canonical_producer_symlink_target(name: str, target: str) -> str:
    """Map package absolute links into the artifact tree without following them."""
    if not isinstance(target, str) or not target:
        raise ArtifactError("runtime package symlink target is malformed")
    if target.startswith("/"):
        if (
            target.startswith("//")
            or "\\" in target
            or any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in target)
            or posixpath.normpath(target) != target
        ):
            raise ArtifactError("runtime package symlink target is ambiguous")
        components = target[1:].split("/")
        if not components or any(part in {"", ".", ".."} for part in components):
            raise ArtifactError("runtime package absolute symlink target is unsafe")
        link_path = _safe_rel(name)
        target_path = PurePosixPath("runtime", "libroot", *components)
        target = posixpath.relpath(str(target_path), str(link_path.parent))
    _safe_symlink(name, target)
    return target


def _os_release(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"').strip("'")
    return values


def _architecture() -> str:
    result = subprocess.run(["dpkg", "--print-architecture"], check=False,
                            capture_output=True, text=True, timeout=5)
    if result.returncode or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,30}", result.stdout.strip()):
        raise ArtifactError("dpkg architecture is unavailable")
    return result.stdout.strip()


def _playwright_version(lock_path: Path) -> str:
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        version = data["packages"]["node_modules/playwright"]["version"]
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ArtifactError("Playwright lock entry is unavailable") from exc
    if not isinstance(version, str) or not _PLAYWRIGHT_RE.fullmatch(version):
        raise ArtifactError("Playwright version is malformed")
    return version


def _input_digest(package_list: Path, source_scripts: list[Path], *,
                  artifact_tool: Path = _ARTIFACT_TOOL,
                  producer_workflow: Path = _PRODUCER_WORKFLOW,
                  browser_lock: Path = _BROWSER_LOCK,
                  trust_config: Path = _TRUST_CONFIG) -> str:
    digest = hashlib.sha256()
    for path in [package_list, *source_scripts, browser_lock, artifact_tool, producer_workflow, trust_config]:
        # Use stable input labels rather than checkout-specific absolute paths;
        # producer and consumer worktrees have different roots.
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(_file_sha256(path)))
    return digest.hexdigest()


def _expected(os_release: Path, package_list: Path, source_scripts: list[Path],
              browser_lock: Path, architecture: str | None = None,
              trust_config: Path = _TRUST_CONFIG) -> dict:
    release = _os_release(os_release)
    if release.get("ID") != "ubuntu" or release.get("VERSION_CODENAME") != "noble":
        raise ArtifactError("browser runtime is supported only on Ubuntu Noble")
    return {
        "os_id": "ubuntu",
        "version_codename": "noble",
        "architecture": architecture or _architecture(),
        "playwright_version": _playwright_version(browser_lock),
        "input_sha256": _input_digest(package_list, source_scripts, browser_lock=browser_lock,
                                      trust_config=trust_config),
    }


def _package_versions(deb_dir: Path) -> list[dict[str, str]]:
    debs = sorted(deb_dir.glob("*.deb"))
    if not debs:
        raise ArtifactError("signed apt package downloads are missing")
    result = []
    for deb in debs:
        completed = subprocess.run(
            [
                "dpkg-deb", "--show",
                r"--showformat=${Package}\n${Version}\n${Architecture}\n",
                str(deb),
            ],
            check=False, capture_output=True, text=True, timeout=10,
        )
        fields = completed.stdout.splitlines()
        if completed.returncode or len(fields) != 3 or any(not field for field in fields):
            raise ArtifactError("downloaded package metadata is malformed")
        result.append({"name": fields[0], "version": fields[1], "architecture": fields[2]})
    return result


def _content_entries(runtime_root: Path) -> list[dict]:
    library_root = runtime_root / "libroot"
    if runtime_root.is_symlink() or library_root.is_symlink() or not library_root.is_dir():
        raise ArtifactError("rootless library tree is missing or unsafe")
    entries: list[dict] = []
    for current, directories, files in os.walk(library_root, topdown=True, followlinks=False):
        base = Path(current)
        kept_dirs = []
        for dirname in sorted(directories):
            path = base / dirname
            relative = path.relative_to(runtime_root).as_posix()
            if path.is_symlink():
                target = _canonical_producer_symlink_target(
                    f"runtime/{relative}", os.readlink(path)
                )
                archive_path = f"runtime/{relative}"
                entries.append({"path": archive_path, "kind": "symlink", "target": target,
                                "mode": stat.S_IMODE(path.lstat().st_mode)})
            elif path.is_dir():
                kept_dirs.append(dirname)
            else:
                raise ArtifactError("library tree contains a special file")
        directories[:] = kept_dirs
        for filename in sorted(files):
            path = base / filename
            relative = path.relative_to(runtime_root).as_posix()
            archive_path = f"runtime/{relative}"
            if path.is_symlink():
                target = _canonical_producer_symlink_target(
                    archive_path, os.readlink(path)
                )
                entries.append({"path": archive_path, "kind": "symlink", "target": target,
                                "mode": stat.S_IMODE(path.lstat().st_mode)})
            elif path.is_file():
                entries.append({"path": archive_path, "kind": "file", "sha256": _file_sha256(path),
                                "mode": stat.S_IMODE(path.stat().st_mode)})
            else:
                raise ArtifactError("library tree contains a special file")
    fonts_path = runtime_root / "fonts.conf"
    if fonts_path.is_symlink() or not fonts_path.is_file():
        raise ArtifactError("rootless font configuration is missing")
    fonts = fonts_path.read_text(encoding="utf-8")
    runtime_prefix = str(runtime_root.resolve())
    if runtime_prefix not in fonts:
        raise ArtifactError("font configuration does not identify the runtime root")
    portable_fonts = fonts.replace(runtime_prefix, "@BROWSER_RUNTIME_ROOT@")
    entries.append({"path": "runtime/fonts.conf", "kind": "file",
                    "sha256": _sha256(portable_fonts.encode("utf-8")),
                    "mode": stat.S_IMODE(fonts_path.stat().st_mode), "portable_fonts": portable_fonts})
    entries.sort(key=lambda item: item["path"])
    if len(entries) == 0 or len(entries) > _MAX_MEMBERS:
        raise ArtifactError("runtime content count is outside bounds")
    return entries


def pack(runtime_root: Path, output: Path, *, package_list: Path,
         source_scripts: list[Path], browser_lock: Path, os_release: Path,
         architecture: str | None = None, deb_dir: Path | None = None,
         producer_commit: str | None = None, trust_config: Path = _TRUST_CONFIG) -> dict:
    if not isinstance(producer_commit, str) or not _GIT_COMMIT_RE.fullmatch(producer_commit):
        raise ArtifactError("producer commit is malformed")
    runtime_root = runtime_root.resolve(strict=True)
    expected = _expected(os_release, package_list, source_scripts, browser_lock, architecture, trust_config)
    entries = _content_entries(runtime_root)
    package_versions = _package_versions(deb_dir or runtime_root / "archives")
    expanded_size = sum(
        len(entry["target"].encode("utf-8")) if entry["kind"] == "symlink"
        else len(entry["portable_fonts"].encode("utf-8")) if "portable_fonts" in entry
        else (runtime_root / entry["path"].removeprefix("runtime/")).stat().st_size
        for entry in entries
    )
    if expanded_size > _MAX_EXPANDED:
        raise ArtifactError("runtime content exceeds expanded size bound")
    manifest_entries = []
    for entry in entries:
        saved = {key: value for key, value in entry.items() if key != "portable_fonts"}
        manifest_entries.append(saved)
    manifest = {
        "format": _FORMAT, "compatibility": expected,
        "packages": package_versions,
        "producer_commit": producer_commit,
        "files": manifest_entries,
    }
    manifest_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.is_symlink():
        raise ArtifactError("refusing a symlink output path")
    fd, temporary = tempfile.mkstemp(prefix=".browser-runtime-", dir=output.parent)
    os.close(fd)
    try:
        with Path(temporary).open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                    library_root = runtime_root / "libroot"
                    directories = [library_root]
                    for current, dirs, _ in os.walk(library_root, topdown=True, followlinks=False):
                        current_path = Path(current)
                        for name in sorted(dirs):
                            path = current_path / name
                            if not path.is_symlink():
                                directories.append(path)
                    for path in sorted(directories, key=lambda item: item.relative_to(runtime_root).as_posix()):
                        info = tarfile.TarInfo(f"runtime/{path.relative_to(runtime_root).as_posix()}/")
                        info.type = tarfile.DIRTYPE
                        info.mode = stat.S_IMODE(path.stat().st_mode)
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        info.mtime = 0
                        archive.addfile(info)
                    for entry in entries:
                        info = tarfile.TarInfo(entry["path"])
                        info.mode = entry["mode"]
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        info.mtime = 0
                        if entry["kind"] == "symlink":
                            info.type = tarfile.SYMTYPE
                            info.linkname = entry["target"]
                            archive.addfile(info)
                        else:
                            info.type = tarfile.REGTYPE
                            if entry["path"] == "runtime/fonts.conf":
                                content = entry["portable_fonts"].encode("utf-8")
                                info.size = len(content)
                                archive.addfile(info, io.BytesIO(content))
                            else:
                                source_path = runtime_root / entry["path"].removeprefix("runtime/")
                                info.size = source_path.stat().st_size
                                with source_path.open("rb") as content:
                                    archive.addfile(info, content)
                    manifest_info = tarfile.TarInfo("manifest.json")
                    manifest_info.mode = 0o600
                    manifest_info.uid = manifest_info.gid = 0
                    manifest_info.uname = manifest_info.gname = ""
                    manifest_info.mtime = 0
                    manifest_info.size = len(manifest_bytes)
                    archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
            raw.flush()
            os.fsync(raw.fileno())
        if Path(temporary).stat().st_size > _MAX_ARCHIVE:
            raise ArtifactError("compressed runtime archive exceeds size bound")
        os.replace(temporary, output)
        directory_fd = os.open(output.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {"archive_sha256": _file_sha256(output), "archive_bytes": output.stat().st_size,
            "file_count": len(entries), "compatibility": expected}


def validate_archive(archive_path: Path, expected: dict) -> dict:
    _check_archive_file(archive_path)
    try:
        with _bounded_tar_snapshot(archive_path) as archive:
            members = archive.getmembers()
            by_name: dict[str, tarfile.TarInfo] = {}
            expanded = 0
            for member in members:
                normalized_name = _normalized_member_name(member)
                if normalized_name != "manifest.json" and not (
                    (member.isdir() and normalized_name in {"runtime", "runtime/libroot"})
                    or normalized_name.startswith("runtime/libroot/")
                    or normalized_name == "runtime/fonts.conf"
                ):
                    raise ArtifactError(f"artifact contains a path outside the runtime inventory: {member.name}")
                if normalized_name in by_name:
                    raise ArtifactError("artifact has duplicate or aliased paths")
                if not (member.isfile() or member.isdir() or member.issym()):
                    raise ArtifactError("artifact contains unsupported archive entries")
                if member.size < 0:
                    raise ArtifactError("artifact has an invalid size")
                expanded += member.size
                if expanded > _MAX_EXPANDED:
                    raise ArtifactError("artifact expansion exceeds size bound")
                if member.issym():
                    _safe_symlink(normalized_name, member.linkname)
                by_name[normalized_name] = member
            _reject_symlink_ancestors(by_name)
            symlinks = {name: member.linkname for name, member in by_name.items() if member.issym()}
            member_kinds = {
                name: "symlink" if member.issym() else "dir" if member.isdir() else "file"
                for name, member in by_name.items()
            }
            for name, target in symlinks.items():
                _resolve_virtual_symlink(name, target, symlinks, member_kinds)
            manifest_member = by_name.get("manifest.json")
            if not manifest_member or not manifest_member.isfile() or manifest_member.size > _MAX_MANIFEST:
                raise ArtifactError("artifact manifest is missing or oversized")
            manifest_stream = archive.extractfile(manifest_member)
            if manifest_stream is None:
                raise ArtifactError("artifact manifest cannot be read")
            manifest = json.loads(manifest_stream.read(_MAX_MANIFEST + 1))
            if not isinstance(manifest, dict) or manifest.get("format") != _FORMAT:
                raise ArtifactError("artifact format is unsupported")
            producer_commit = manifest.get("producer_commit")
            if not isinstance(producer_commit, str) or not _GIT_COMMIT_RE.fullmatch(producer_commit):
                raise ArtifactError("artifact producer commit is missing or malformed")
            compatibility = manifest.get("compatibility")
            if compatibility != expected:
                raise ArtifactError("artifact runtime compatibility does not match this job")
            entries = manifest.get("files")
            if not isinstance(entries, list) or len(entries) > _MAX_MEMBERS:
                raise ArtifactError("artifact file manifest is malformed")
            expected_names = set()
            for item in entries:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise ArtifactError("artifact file record is malformed")
                name = item["path"]
                _safe_rel(name)
                if not (name.startswith("runtime/libroot/") or name == "runtime/fonts.conf"):
                    raise ArtifactError("artifact file path is outside the supported runtime inventory")
                if name in expected_names:
                    raise ArtifactError("artifact file path is invalid or duplicated")
                expected_names.add(name)
                member = by_name.get(name)
                if member is None:
                    raise ArtifactError("artifact content is missing")
                if item.get("kind") == "file":
                    if not member.isfile() or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256", ""))):
                        raise ArtifactError("artifact file record does not match archive")
                    source = archive.extractfile(member)
                    if source is None:
                        raise ArtifactError("artifact content cannot be read")
                    digest = hashlib.sha256()
                    actual_size = 0
                    while block := source.read(1024 * 1024):
                        actual_size += len(block)
                        if actual_size > _MAX_EXPANDED:
                            raise ArtifactError("artifact file exceeds size bound")
                        digest.update(block)
                    if digest.hexdigest() != item["sha256"]:
                        raise ArtifactError("artifact file hash mismatch")
                elif item.get("kind") == "symlink":
                    if not member.issym() or item.get("target") != member.linkname:
                        raise ArtifactError("artifact symlink record does not match archive")
                    _safe_symlink(name, member.linkname)
                else:
                    raise ArtifactError("artifact file kind is unsupported")
            actual_content = {name for name, member in by_name.items()
                              if name.startswith("runtime/") and not member.isdir()}
            if actual_content != expected_names:
                raise ArtifactError("archive and manifest inventories differ")
            packages = manifest.get("packages")
            if not isinstance(packages, list) or not packages:
                raise ArtifactError("artifact package metadata is missing")
            package_names = set()
            for package in packages:
                if not isinstance(package, dict):
                    raise ArtifactError("artifact package metadata is malformed")
                name, version, architecture = (package.get("name"), package.get("version"),
                                               package.get("architecture"))
                if (not isinstance(name, str) or not _PACKAGE_NAME_RE.fullmatch(name)
                        or not isinstance(version, str) or not version or len(version) > 256
                        or not isinstance(architecture, str)
                        or architecture not in {expected["architecture"], "all"}
                        or name in package_names):
                    raise ArtifactError("artifact package metadata is malformed")
                package_names.add(name)
            declared_packages = {line.strip() for line in _PACKAGE_LIST.read_text(encoding="utf-8").splitlines()
                                 if line.strip() and not line.lstrip().startswith("#")}
            if not declared_packages.issubset(package_names):
                raise ArtifactError("artifact package metadata omits declared runtime packages")
            return manifest
    except (OSError, tarfile.TarError, EOFError, UnicodeError, json.JSONDecodeError,
            RecursionError, KeyError) as exc:
        if isinstance(exc, ArtifactError):
            raise
        raise ArtifactError("artifact could not be parsed safely") from exc


def install(archive_path: Path, destination: Path, *, expected: dict,
            github_env: Path | None = None) -> dict:
    manifest = validate_archive(archive_path, expected)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise ArtifactError("runtime destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.parent.is_symlink():
        raise ArtifactError("runtime destination parent is unsafe")
    stage = Path(tempfile.mkdtemp(prefix=".browser-runtime-stage-", dir=destination.parent))
    directory_modes = []
    try:
        with _bounded_tar_snapshot(archive_path) as bundle:
            members = {}
            for item in bundle.getmembers():
                name = _normalized_member_name(item)
                if name in members:
                    raise ArtifactError("artifact has duplicate or aliased paths")
                members[name] = item
            for name, member in sorted(members.items()):
                if not name.startswith("runtime/") or member.issym():
                    continue
                relative = PurePosixPath(name).relative_to("runtime")
                target = stage.joinpath(*relative.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True, mode=0o700)
                    directory_modes.append((target, member.mode & 0o777))
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if name == "runtime/fonts.conf":
                    source = bundle.extractfile(member)
                    if source is None:
                        raise ArtifactError("font configuration is unreadable")
                    content = source.read(_MAX_MANIFEST + 1)
                    if len(content) > _MAX_MANIFEST:
                        raise ArtifactError("font configuration exceeds bound")
                    text = content.decode("utf-8").replace("@BROWSER_RUNTIME_ROOT@", str(destination))
                    data = text.encode("utf-8")
                    with target.open("xb") as output:
                        output.write(data)
                else:
                    source = bundle.extractfile(member)
                    if source is None:
                        raise ArtifactError("runtime library is unreadable")
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(target, flags, member.mode & 0o777)
                    with os.fdopen(fd, "wb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                os.chmod(target, member.mode & 0o777)
            for name, member in sorted(members.items()):
                if not member.issym():
                    continue
                relative = PurePosixPath(name).relative_to("runtime")
                target = stage.joinpath(*relative.parts)
                _assert_no_symlink_parents(stage, target)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(member.linkname, target)
        for target, mode in sorted(directory_modes, key=lambda item: len(item[0].parts), reverse=True):
            os.chmod(target, mode)
        os.replace(stage, destination)
        directory_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    if github_env:
        existing = os.environ.get("LD_LIBRARY_PATH", "")
        libraries = f"{destination}/libroot/usr/lib/x86_64-linux-gnu:{destination}/libroot/lib/x86_64-linux-gnu"
        if existing:
            libraries += ":" + existing
        with github_env.open("a", encoding="utf-8") as stream:
            stream.write(f"LD_LIBRARY_PATH={libraries}\n")
            stream.write(f"FONTCONFIG_FILE={destination}/fonts.conf\n")
    return {"installed": True, "file_count": len(manifest["files"]),
            "playwright_version": manifest["compatibility"]["playwright_version"]}


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--package-list", type=Path, default=Path("scripts/browser-runtime-packages.txt"))
    parser.add_argument("--source-script", type=Path, default=Path("scripts/prepare-browser-libs.sh"))
    parser.add_argument("--browser-lock", type=Path, default=Path("ui/package-lock.json"))
    parser.add_argument("--trust-config", type=Path, default=_TRUST_CONFIG)
    parser.add_argument("--os-release", type=Path, default=Path("/etc/os-release"))
    parser.add_argument("--architecture", help="override only for deterministic compatibility tests")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("pack")
    build.add_argument("--runtime-root", type=Path, required=True)
    build.add_argument("--debs", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    _common(build)
    verify = sub.add_parser("verify")
    verify.add_argument("--archive", type=Path, required=True)
    verify.add_argument("--producer-commit")
    _common(verify)
    use = sub.add_parser("install")
    use.add_argument("--archive", type=Path, required=True)
    use.add_argument("--destination", type=Path, required=True)
    use.add_argument("--github-env", type=Path)
    _common(use)
    trust = sub.add_parser("trust-mode")
    trust.add_argument("--trust-config", type=Path, default=_TRUST_CONFIG)
    sign = sub.add_parser("sign")
    sign.add_argument("--archive", type=Path, required=True)
    sign.add_argument("--envelope", type=Path, required=True)
    sign.add_argument("--signature", type=Path, required=True)
    sign.add_argument("--private-key", type=Path, required=True)
    _common(sign)
    signed_verify = sub.add_parser("verify-signature")
    signed_verify.add_argument("--archive", type=Path, required=True)
    signed_verify.add_argument("--envelope", type=Path, required=True)
    signed_verify.add_argument("--signature", type=Path, required=True)
    signed_verify.add_argument("--run-metadata", type=Path, required=True)
    signed_verify.add_argument("--repository", required=True)
    signed_verify.add_argument("--run-id", type=int, required=True)
    _common(signed_verify)
    run_check = sub.add_parser("verify-run")
    run_check.add_argument("--run-metadata", type=Path, required=True)
    run_check.add_argument("--repository", required=True)
    run_check.add_argument("--run-id", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "trust-mode":
            result = {"mode": _load_trust_config(args.trust_config)["mode"]}
        elif args.command == "verify-run":
            metadata = _load_run_metadata(args.run_metadata, args.repository, args.run_id)
            result = {"head_sha": metadata["head_sha"], "run_id": metadata["id"]}
        else:
            source_scripts = [args.source_script]
            expected = _expected(args.os_release, args.package_list, source_scripts, args.browser_lock,
                                 args.architecture, args.trust_config)
        if args.command == "pack":
            result = pack(args.runtime_root, args.output, package_list=args.package_list,
                          source_scripts=source_scripts, browser_lock=args.browser_lock,
                          os_release=args.os_release, architecture=args.architecture, deb_dir=args.debs,
                          producer_commit=os.environ.get("GITHUB_SHA"), trust_config=args.trust_config)
        elif args.command == "verify":
            manifest = validate_archive(args.archive, expected)
            if args.producer_commit and manifest["producer_commit"] != args.producer_commit:
                raise ArtifactError("artifact producer commit differs from trusted workflow run")
            result = {"verified_content": True, "files": len(manifest["files"]),
                      "compatibility": manifest["compatibility"],
                      "producer_commit": manifest["producer_commit"]}
        elif args.command == "install":
            result = install(args.archive, args.destination, expected=expected, github_env=args.github_env)
        elif args.command == "sign":
            result = sign_archive(args.archive, args.envelope, args.signature, expected=expected,
                                  trust_config=args.trust_config, private_key=args.private_key)
        elif args.command == "verify-signature":
            manifest = verify_signed_archive(args.archive, args.envelope, args.signature, expected=expected,
                                             trust_config=args.trust_config, run_metadata_path=args.run_metadata,
                                             repository=args.repository, expected_run_id=args.run_id)
            result = {"verified_signature": True, "producer_commit": manifest["producer_commit"],
                      "input_sha256": manifest["compatibility"]["input_sha256"]}
    except (ArtifactError, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"browser runtime refused: {exc}\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
