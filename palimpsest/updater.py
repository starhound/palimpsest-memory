"""Fail-closed updates from the canonical public Palimpsest release.

Only a stable, immutable, published GitHub release of the fixed repository is
accepted.  Every downloaded byte is pinned to the API asset SHA-256 *and* the
release checksum manifest.  ``--check`` is strictly read-only.  ``--stage-only``
downloads and verifies the wheel for source or service deployments without
touching the runtime.  The default update changes exactly one thing: the
``palimpsest-memory`` wheel in the active virtual environment, after staging the
installed public wheel for rollback.  Runtime data, services, configuration,
Docker assets and native plugins are never touched.

Because pip records the wheel archive's SHA-256 in ``direct_url.json``, apply
also requires that digest to match the verified published wheel for the
installed version; a custom same-version build is refused rather than replaced.
Installs are hash-checked, isolated pip invocations from a private requirements
file, and every cached release is re-verified by asset digest and length.

Crash recovery is a documented limitation: the rollback is an in-process action
only.  If this process is killed after pip has replaced the wheel but before
verification finishes, the unverified wheel remains installed because there is
no durable update journal.  Re-run ``--check`` and install the published wheel
again to recover; never assume a killed apply left the runtime untouched.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import compat32
from pathlib import Path

try:  # POSIX advisory locking keeps concurrent updates from interleaving.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback below
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None
try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 declares the tomli extra
    import tomli as tomllib

REPOSITORY = "starhound/palimpsest-memory"
REPOSITORY_ID = 1475698456
API_ROOT = "https://api.github.com"
WEB_ROOT = "https://github.com"
USER_AGENT = "palimpsest-updater/0.14"

API_HOSTS = frozenset({"api.github.com"})
DOWNLOAD_HOSTS = frozenset(
    {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
)

MAX_API_BYTES = 1_048_576
MAX_MANIFEST_BYTES = 65_536
MAX_WHEEL_BYTES = 64 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_WHEEL_MEMBERS = 20_000
MAX_ASSET_BYTES = 512 * 1024 * 1024
API_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 30.0
DOWNLOAD_DEADLINE = 300.0
MAX_REDIRECTS = 5
MAX_ASSETS = 100

_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_TAG_RE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_DIGEST_RE = re.compile(r"sha256:([0-9a-f]{64})")
_MANIFEST_RE = re.compile(r"([0-9a-f]{64}) [ *]?(\S+)")
_PYTHON_CLAUSE_RE = re.compile(r"(~=|===|==|!=|>=|<=|>|<)\s*([0-9]+(?:\.[0-9]+)*(?:\.\*)?)")
_HEX64_RE = re.compile(r"[0-9a-fA-F]{64}")
_FORBIDDEN_NAME_CHARS = set('/\\:*?"<>|')


class UpdateError(RuntimeError):
    """A sanitized, user-facing update failure; safe to print from the CLI."""


@dataclass(frozen=True)
class Release:
    version: str
    tag: str
    id: int


@dataclass(frozen=True)
class WheelInfo:
    version: str
    requires: tuple[str, ...]
    requires_python: str


@dataclass(frozen=True)
class StagedWheel:
    path: Path
    manifest: Path
    sha256: str
    info: WheelInfo


# ---------------------------------------------------------------------------
# Version and local installation inspection
# ---------------------------------------------------------------------------

def _parse_version(text) -> tuple[int, int, int]:
    if not isinstance(text, str):
        raise UpdateError("The release version is not a valid stable semantic version.")
    match = _VERSION_RE.fullmatch(text)
    if match is None:
        raise UpdateError("The release version is not a valid stable semantic version.")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def _source_version() -> str | None:
    """Return the version of the source checkout executing this module."""
    package = Path(__file__).resolve().parent
    pyproject = package.parent / "pyproject.toml"
    if package.name != "palimpsest" or not pyproject.is_file():
        return None
    try:
        document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None
    project = document.get("project")
    if not isinstance(project, dict) or project.get("name") != REPOSITORY.split("/")[1]:
        return None
    version = project.get("version")
    if not isinstance(version, str) or _VERSION_RE.fullmatch(version) is None:
        return None
    return version


def _installed_distribution():
    """Return the Palimpsest distribution installed in the active environment.

    Scoped to the interpreter's own purelib so an ambient ``PYTHONPATH`` copy
    can never masquerade as the runtime that would be replaced.
    """
    site = _site_packages()
    try:
        found = list(importlib.metadata.distributions(path=[str(site)]))
    except OSError:
        return None
    matches = []
    for distribution in found:
        try:
            name = distribution.metadata.get("Name") or ""
        except (KeyError, OSError):
            continue
        if _normalize_name(str(name)) == "palimpsest-memory":
            matches.append(distribution)
    if len(matches) > 1:
        raise UpdateError("Refusing to update: more than one Palimpsest distribution is "
                          "installed in this environment.")
    return matches[0] if matches else None


def _installed_version() -> str | None:
    distribution = _installed_distribution()
    if distribution is None:
        return None
    version = distribution.version
    return version if isinstance(version, str) and _VERSION_RE.fullmatch(version) else version


def _venv_prefix() -> Path:
    return Path(sys.prefix).resolve()


def _venv_problem(prefix) -> str | None:
    """Describe why a path is not a usable virtual-environment prefix."""
    try:
        prefix = Path(prefix).resolve()
    except OSError:  # pragma: no cover - defensive
        return "Refusing to update: the environment prefix cannot be resolved."
    if not prefix.is_dir():
        return "Refusing to update: the environment prefix is not a directory."
    config = prefix / "pyvenv.cfg"
    try:
        if config.is_symlink() or not config.is_file():
            return ("Refusing to update: the active prefix is not a virtual environment "
                    "(pyvenv.cfg is missing).")
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "Refusing to update: the virtual-environment configuration cannot be read."
    home = [line.split("=", 1)[1].strip()
            for line in text.splitlines()
            if "=" in line and line.split("=", 1)[0].strip().lower() == "home"]
    if not home or not home[0]:
        return "Refusing to update: the virtual-environment configuration is incomplete."
    if prefix in (Path("/usr"), Path("/usr/local")):
        return ("Refusing to update: the active prefix is the system Python, not a virtual "
                "environment.")
    return None


def _in_virtualenv() -> bool:
    if sys.prefix == sys.base_prefix:
        return False
    return _venv_problem(_venv_prefix()) is None


def _virtual_env_mismatch() -> str | None:
    """Refuse when an activated VIRTUAL_ENV names a different interpreter."""
    declared = os.environ.get("VIRTUAL_ENV")
    if not declared:
        return None
    try:
        declared_path = Path(declared).resolve()
    except OSError:  # pragma: no cover - defensive
        return ("Refusing to update: VIRTUAL_ENV cannot be resolved; activate the target "
                "virtual environment explicitly.")
    if declared_path != _venv_prefix():
        return ("Refusing to update: VIRTUAL_ENV points at a different virtual environment "
                "than the interpreter being changed. Activate the target environment or unset "
                "VIRTUAL_ENV.")
    return None


def _site_packages() -> Path:
    return Path(sysconfig.get_path("purelib"))


def _stdlib_dir() -> Path:
    return Path(sysconfig.get_path("stdlib"))


def _distribution_text(distribution, name: str) -> str | None:
    try:
        return distribution.read_text(name)
    except (FileNotFoundError, IsADirectoryError, KeyError, OSError):
        return None


def _installed_archive_sha256(distribution) -> str | None:
    """Return the wheel archive SHA-256 recorded by pip, or None when absent."""
    text = _distribution_text(distribution, "direct_url.json")
    if not text:
        return None
    try:
        direct = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(direct, dict) or "dir_info" in direct or "vcs_info" in direct:
        return None
    archive = direct.get("archive_info")
    if not isinstance(archive, dict):
        return None
    value = archive.get("hash")
    if isinstance(value, str):
        algorithm, _, digest = value.partition("=")
        digest = digest.strip().lower()
        if algorithm.strip().lower() == "sha256" and _HEX64_RE.fullmatch(digest):
            return digest
        return None
    hashes = archive.get("hashes")
    if isinstance(hashes, dict):
        candidate = hashes.get("sha256")
        if isinstance(candidate, str) and _HEX64_RE.fullmatch(candidate.strip()):
            return candidate.strip().lower()
    return None


def _install_kind_problem(distribution, site_packages: Path, stdlib: Path,
                          prefix: Path) -> str | None:
    """Describe why an installation cannot be safely replaced, or None."""
    direct_url = _distribution_text(distribution, "direct_url.json")
    if direct_url:
        try:
            direct = json.loads(direct_url)
        except (TypeError, ValueError):
            return "Refusing to update: the installation origin metadata is unreadable."
        if not isinstance(direct, dict):
            return "Refusing to update: the installation origin metadata is unreadable."
        if "dir_info" in direct:
            if isinstance(direct["dir_info"], dict) and direct["dir_info"].get("editable"):
                return ("Refusing to update an editable (source) install. Install the published "
                        "wheel or use --stage-only.")
            return ("Refusing to update a source-directory install. Install the published wheel "
                    "or use --stage-only.")
        if "vcs_info" in direct:
            return ("Refusing to update a source-control install. Install the published wheel "
                    "or use --stage-only.")
        if "archive_info" not in direct:
            return "Refusing to update: the installation origin is not a wheel archive."
    if not (_distribution_text(distribution, "WHEEL") or "").strip():
        return ("Refusing to update an installation that has no wheel metadata (a source "
                "install). Install the published wheel or use --stage-only.")
    installer = (_distribution_text(distribution, "INSTALLER") or "").strip().lower()
    if installer != "pip":
        if installer:
            return (f"Refusing to update an installation managed by {installer!r} rather than "
                    "pip in an active virtual environment.")
        return ("Refusing to update: the installer of this wheel cannot be verified as pip. "
                "Use --stage-only.")
    try:
        init = Path(distribution.locate_file("palimpsest/__init__.py")).resolve()
        site = site_packages.resolve()
    except (OSError, TypeError):
        return "Refusing to update: the installed package location cannot be verified."
    if not init.is_relative_to(site):
        return ("Refusing to update a package that resolves outside the virtual environment's "
                "site-packages (source or system install). Use --stage-only.")
    # PEP 668 marks the *base* interpreter.  pip deliberately exempts virtual
    # environments, so a marker next to the base stdlib must not blanket-refuse
    # a valid venv.  Only a marker inside the active prefix blocks the update.
    markers = [Path(prefix) / "EXTERNALLY-MANAGED"]
    try:
        stdlib_resolved = Path(stdlib).resolve()
        if stdlib_resolved.is_relative_to(Path(prefix).resolve()):
            markers.append(stdlib_resolved / "EXTERNALLY-MANAGED")
    except OSError:  # pragma: no cover - defensive
        pass
    if any(marker.is_file() for marker in markers):
        return ("Refusing to update an externally-managed Python environment. Use --stage-only "
                "and let the platform package manager own the runtime.")
    if not os.access(site, os.W_OK):
        return ("Refusing to update a site-packages directory managed by the system (not "
                "writable). Use --stage-only.")
    return None


def _pip_available(interpreter: str) -> bool:
    try:
        result = subprocess.run([interpreter, "-I", "-m", "pip", "--version"],
                                capture_output=True, text=True, timeout=60,
                                env=_subprocess_env(), check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _apply_preflight():
    if not _in_virtualenv():
        raise UpdateError("The update command changes only an activated virtual environment. "
                          "Activate the target venv, or use --stage-only.")
    mismatch = _virtual_env_mismatch()
    if mismatch:
        raise UpdateError(mismatch)
    distribution = _installed_distribution()
    if distribution is None:
        raise UpdateError("Palimpsest is not installed as a wheel in this virtual environment. "
                          "Install the published wheel first, or use --stage-only.")
    problem = _install_kind_problem(distribution, _site_packages(), _stdlib_dir(),
                                    _venv_prefix())
    if problem:
        raise UpdateError(problem)
    if _installed_archive_sha256(distribution) is None:
        raise UpdateError("Refusing to update: the installed wheel's archive SHA-256 origin "
                          "cannot be matched to a published release. Reinstall the published "
                          "wheel first, or use --stage-only.")
    if not _pip_available(_target_python()):
        raise UpdateError("pip is not available in this virtual environment; the wheel cannot "
                          "be replaced safely. Use --stage-only.")
    version = distribution.version
    _parse_version(version)
    return distribution, version


def _target_python() -> str:
    return sys.executable


def _subprocess_env() -> dict[str, str]:
    """An offline, credential-free environment for pip and smoke checks."""
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT"}:
            continue
        if (upper.startswith("PIP_") or upper.startswith("GITHUB_")
                or upper.startswith("GH_")):
            continue
        env[key] = value
    env.update({
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_INPUT": "1",
        "PYTHONNOUSERSITE": "1",
    })
    return env


# ---------------------------------------------------------------------------
# Anonymous HTTPS transport
# ---------------------------------------------------------------------------

def _build_request(url: str, *, accept: str = "application/vnd.github+json"):
    return urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": accept},
        method="GET",
    )


def _check_destination(url: str, allowed_hosts: frozenset[str]) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise UpdateError("The update download destination is not a valid HTTPS URL.") from None
    if (parsed.scheme != "https" or parsed.hostname not in allowed_hosts
            or port not in (None, 443) or parsed.username is not None
            or parsed.password is not None):
        raise UpdateError("The update was redirected to an unapproved HTTPS destination.")


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    """Allow only anonymous HTTPS redirects to known release hosts."""

    def __init__(self, allowed: frozenset[str] | set[str], max_redirects: int = MAX_REDIRECTS):
        super().__init__()
        self.allowed = frozenset(allowed)
        self.remaining = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_destination(newurl, self.allowed)
        if self.remaining <= 0:
            raise UpdateError("The update download exceeded the redirect limit.")
        self.remaining -= 1
        if req is None:
            return _build_request(newurl, accept="application/octet-stream")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(allowed: frozenset[str], max_redirects: int):
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
        _SafeRedirects(allowed, max_redirects),
    )


def _open_url(url: str, *, allowed_hosts: frozenset[str] = API_HOSTS,
              max_redirects: int = 0, accept: str = "application/vnd.github+json",
              timeout: float = API_TIMEOUT):
    _check_destination(url, allowed_hosts)
    opener = _opener(allowed_hosts, max_redirects)
    try:
        response = opener.open(_build_request(url, accept=accept), timeout=timeout)
    except urllib.error.HTTPError as error:
        if error.code in (403, 429):
            raise UpdateError("The anonymous GitHub API rate limit was reached; try again later."
                              ) from None
        if error.code == 404:
            raise UpdateError("The requested public release was not found.") from None
        raise UpdateError(f"The GitHub request failed with status {error.code}.") from None
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, OSError):
        raise UpdateError("The update network request failed; check anonymous HTTPS "
                          "connectivity to the public release host.") from None
    _check_destination(response.geturl(), allowed_hosts)
    return response


def _read_limited(response, *, limit: int, deadline: float) -> bytes:
    chunks = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise UpdateError("The update download timed out.")
        chunk = response.read(min(65536, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise UpdateError("The release file is larger than the allowed limit.")
        chunks.append(chunk)
    return b"".join(chunks)


def _response_status(response) -> int:
    status = getattr(response, "status", None)
    if status is None:
        try:
            status = response.getcode()
        except AttributeError:  # pragma: no cover - defensive
            status = 200
    return int(status)


def _http_json(url: str):
    deadline = time.monotonic() + API_TIMEOUT
    with _open_url(url, allowed_hosts=API_HOSTS, max_redirects=0) as response:
        _check_destination(response.geturl(), API_HOSTS)
        status = _response_status(response)
        if status in (403, 429):
            raise UpdateError("The anonymous GitHub API rate limit was reached; try again later.")
        if status == 404:
            raise UpdateError("The requested public release was not found.")
        if status != 200:
            raise UpdateError("The GitHub API did not return a release document.")
        data = _read_limited(response, limit=MAX_API_BYTES, deadline=deadline)
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UpdateError("The GitHub API returned an invalid JSON response.") from None


def _http_bytes(url: str, *, limit: int) -> bytes:
    deadline = time.monotonic() + API_TIMEOUT
    with _open_url(url, allowed_hosts=DOWNLOAD_HOSTS, max_redirects=MAX_REDIRECTS,
                   accept="application/octet-stream", timeout=DOWNLOAD_TIMEOUT) as response:
        _check_destination(response.geturl(), DOWNLOAD_HOSTS)
        if _response_status(response) != 200:
            raise UpdateError("The release file download failed.")
        return _read_limited(response, limit=limit, deadline=deadline)


def _http_download(url: str, destination, *, limit: int, expected_size: int,
                   deadline: float) -> None:
    path = Path(destination)
    try:
        with _open_url(url, allowed_hosts=DOWNLOAD_HOSTS, max_redirects=MAX_REDIRECTS,
                       accept="application/octet-stream",
                       timeout=DOWNLOAD_TIMEOUT) as response:
            _check_destination(response.geturl(), DOWNLOAD_HOSTS)
            if _response_status(response) != 200:
                raise UpdateError("The release wheel download failed.")
            total = 0
            with path.open("wb") as handle:
                while True:
                    if time.monotonic() > deadline:
                        raise UpdateError("The update download timed out.")
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise UpdateError("The release file is larger than the allowed limit.")
                    handle.write(chunk)
        if total != expected_size:
            raise UpdateError("The release file has an unexpected size.")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Release metadata validation
# ---------------------------------------------------------------------------

def _fetch_repository() -> dict:
    payload = _http_json(f"{API_ROOT}/repos/{REPOSITORY}")
    if not isinstance(payload, dict):
        raise UpdateError("The canonical Palimpsest repository response was invalid.")
    if (payload.get("id") != REPOSITORY_ID or payload.get("full_name") != REPOSITORY
            or payload.get("private") is not False):
        raise UpdateError("The canonical Palimpsest repository identity did not match; "
                          "refusing to trust the release.")
    return payload


def _select_release(payload) -> Release:
    if not isinstance(payload, dict):
        raise UpdateError("The public release response was invalid.")
    if payload.get("draft") is not False or payload.get("prerelease") is not False:
        raise UpdateError("Only a stable published release can be used; this release is a "
                          "draft or pre-release.")
    if payload.get("immutable") is not True:
        raise UpdateError("Only an immutable published release can be used.")
    tag = payload.get("tag_name")
    if not isinstance(tag, str):
        raise UpdateError("The public release has no valid stable tag.")
    match = _TAG_RE.fullmatch(tag)
    if match is None:
        raise UpdateError("The public release tag is not a stable version tag.")
    version = ".".join(match.groups())
    release_id = payload.get("id")
    if type(release_id) is not int or release_id < 1:
        raise UpdateError("The public release has no valid identifier.")
    if payload.get("url") != f"{API_ROOT}/repos/{REPOSITORY}/releases/{release_id}":
        raise UpdateError("The public release response does not belong to the canonical repository.")
    if payload.get("html_url") != f"{WEB_ROOT}/{REPOSITORY}/releases/tag/{tag}":
        raise UpdateError("The public release page does not belong to the canonical repository.")
    published = payload.get("published_at")
    if not isinstance(published, str) or not published:
        raise UpdateError("The public release is not published.")
    return Release(version=version, tag=tag, id=release_id)


def _fetch_latest_release() -> Release:
    return _select_release(
        _http_json(f"{API_ROOT}/repos/{REPOSITORY}/releases/latest"))


def _fetch_release_by_tag(version: str) -> Release:
    payload = _http_json(f"{API_ROOT}/repos/{REPOSITORY}/releases/tags/v{version}")
    release = _select_release(payload)
    if release.version != version:
        raise UpdateError("The rollback release tag did not match the installed version.")
    return release


def _safe_asset_name(name) -> str:
    if (not isinstance(name, str) or not name or len(name) > 200
            or name != name.strip() or name in {".", ".."}
            or any(char in _FORBIDDEN_NAME_CHARS or ord(char) < 32 for char in name)):
        raise UpdateError("A release asset has an unsafe name; refusing to download it.")
    return name


def _select_assets(assets, release: Release):
    if not isinstance(assets, list) or not assets:
        raise UpdateError("The public release has no assets.")
    if len(assets) > MAX_ASSETS:
        raise UpdateError("The public release has too many assets to verify safely.")
    by_name: dict[str, dict] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            raise UpdateError("A release asset entry is invalid.")
        name = _safe_asset_name(asset.get("name"))
        if name in by_name:
            raise UpdateError("The public release lists a duplicate asset name.")
        if asset.get("state") != "uploaded":
            raise UpdateError("A release asset is not fully uploaded.")
        size = asset.get("size")
        if type(size) is not int or size < 1 or size > MAX_ASSET_BYTES:
            raise UpdateError("A release asset has an invalid size.")
        digest = asset.get("digest")
        match = _DIGEST_RE.fullmatch(digest) if isinstance(digest, str) else None
        if match is None:
            raise UpdateError("A release asset has no verifiable SHA-256 digest.")
        url = asset.get("browser_download_url")
        expected_url = f"{WEB_ROOT}/{REPOSITORY}/releases/download/{release.tag}/{name}"
        if url != expected_url:
            raise UpdateError("A release asset does not use the exact-tag canonical download URL.")
        asset = dict(asset)
        asset["digest"] = match.group(1)
        by_name[name] = asset
    wheel_name = _wheel_name(release.version)
    wheel = by_name.get(wheel_name)
    manifest = by_name.get("SHA256SUMS")
    if wheel is None:
        raise UpdateError("The public release does not contain the expected Palimpsest wheel.")
    if manifest is None:
        raise UpdateError("The public release does not contain the SHA256SUMS manifest.")
    if wheel["size"] > MAX_WHEEL_BYTES:
        raise UpdateError("The release wheel is larger than the allowed limit.")
    if manifest["size"] > MAX_MANIFEST_BYTES:
        raise UpdateError("The release checksum manifest is larger than the allowed limit.")
    return {"wheel": wheel, "manifest": manifest}


def _wheel_name(version: str) -> str:
    return f"palimpsest_memory-{version}-py3-none-any.whl"


# ---------------------------------------------------------------------------
# Checksum manifest and wheel inspection
# ---------------------------------------------------------------------------

def _parse_manifest(data: bytes, wheel_name: str) -> dict[str, str]:
    if len(data) > MAX_MANIFEST_BYTES:
        raise UpdateError("The release checksum manifest is larger than the allowed limit.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise UpdateError("The release checksum manifest is not valid UTF-8.") from None
    lines = text.splitlines()
    if not lines or len(lines) > 64:
        raise UpdateError("The release checksum manifest is empty or malformed.")
    entries: dict[str, str] = {}
    for line in lines:
        match = _MANIFEST_RE.fullmatch(line)
        if match is None:
            raise UpdateError("The release checksum manifest is malformed.")
        digest, name = match.groups()
        if name != name.strip():
            raise UpdateError("The release checksum manifest has an unsafe file name.")
        _safe_asset_name(name)
        if name in entries:
            raise UpdateError("The release checksum manifest has a duplicate entry.")
        entries[name] = digest
    if wheel_name not in entries:
        raise UpdateError("The release checksum manifest does not list the release wheel.")
    return entries


def _safe_zip_member(name: str) -> None:
    if (not isinstance(name, str) or not name or name.startswith("/")
            or "\\" in name or "\x00" in name
            or any(ord(char) < 32 for char in name)
            or any(part in {"", ".", ".."} for part in name.split("/")[:-1])):
        raise UpdateError("The release wheel contains an unsafe archive member.")
    if name.split("/")[-1] in {"", ".", ".."}:
        raise UpdateError("The release wheel contains an unsafe archive member.")
    if len(name.split("/")[0]) == 2 and name.split("/")[0][1] == ":":
        raise UpdateError("The release wheel contains an unsafe archive member.")


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _requires_python_ok(spec, version_info) -> bool:
    if not isinstance(spec, str):
        raise UpdateError("The release wheel does not declare a valid Python requirement.")
    text = spec.strip()
    if not text:
        raise UpdateError("The release wheel does not declare a valid Python requirement.")
    current = tuple(int(part) for part in version_info[:3])
    while len(current) < 3:
        current += (0,)  # pragma: no cover - Python always reports three parts
    for clause in text.split(","):
        clause = clause.strip()
        match = _PYTHON_CLAUSE_RE.fullmatch(clause)
        if match is None:
            raise UpdateError("The release wheel's Python requirement cannot be verified.")
        operator, value = match.groups()
        wildcard = value.endswith(".*")
        numbers = value[:-2] if wildcard else value
        parts = tuple(int(part) for part in numbers.split("."))
        padded = parts + (0,) * (3 - len(parts)) if len(parts) < 3 else parts
        if operator == "===":
            if wildcard or numbers != ".".join(str(part) for part in current):
                return False
        elif operator in ("==", "!="):
            matches = current[:len(parts)] == parts if wildcard else current == padded
            if (operator == "==" and not matches) or (operator == "!=" and matches):
                return False
        elif operator == ">=":
            if current < padded:
                return False
        elif operator == ">":
            if current <= padded:
                return False
        elif operator == "<=":
            if current > padded:
                return False
        elif operator == "<":
            if current >= padded:
                return False
        elif operator == "~=":
            if len(parts) < 2:
                raise UpdateError("The release wheel's Python requirement cannot be verified.")
            if current < padded:
                return False
            upper = list(parts[:-1])
            upper[-1] += 1
            upper += [0] * (3 - len(upper))
            if current >= tuple(upper[:3]):
                return False
        else:  # pragma: no cover - regex exhausts operators
            raise UpdateError("The release wheel's Python requirement cannot be verified.")
    return True


def _inspect_wheel(path: Path, version: str) -> WheelInfo:
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        raise UpdateError("The release wheel could not be read.") from None
    if size < 1 or size > MAX_WHEEL_BYTES:
        raise UpdateError("The release wheel has an invalid size.")
    if not zipfile.is_zipfile(path):
        raise UpdateError("The release wheel is not a valid wheel archive.")
    dist_info = f"palimpsest_memory-{version}.dist-info"
    required = {f"{dist_info}/METADATA", f"{dist_info}/WHEEL", f"{dist_info}/RECORD",
                "palimpsest/__init__.py"}
    seen: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if not members or len(members) > MAX_WHEEL_MEMBERS:
                raise UpdateError("The release wheel has an invalid number of archive members.")
            for member in members:
                _safe_zip_member(member.filename)
                if member.filename in seen:
                    raise UpdateError("The release wheel contains a duplicate archive member.")
                seen.add(member.filename)
                mode = (member.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise UpdateError("The release wheel contains a symbolic link.")
                total += max(member.file_size, 0)
                if total > MAX_UNCOMPRESSED_BYTES:
                    raise UpdateError("The release wheel expands beyond the allowed limit.")
            if not required.issubset(seen):
                raise UpdateError("The release wheel is missing required package metadata.")
            metadata = BytesParser(policy=compat32).parsebytes(
                archive.read(f"{dist_info}/METADATA"))
            wheel_text = archive.read(f"{dist_info}/WHEEL").decode("utf-8", "replace")
            record_text = archive.read(f"{dist_info}/RECORD").decode("utf-8", "replace")
    except UpdateError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError):
        raise UpdateError("The release wheel could not be inspected safely.") from None
    name = str(metadata.get("Name", "")).strip()
    wheel_version = str(metadata.get("Version", "")).strip()
    requires_python = str(metadata.get("Requires-Python", "")).strip()
    if _normalize_name(name) != "palimpsest-memory" or wheel_version != version:
        raise UpdateError("The release wheel metadata does not match the published version.")
    if not requires_python:
        raise UpdateError("The release wheel does not declare a Python requirement.")
    if not _requires_python_ok(requires_python, sys.version_info):
        raise UpdateError("The release wheel requires a different Python version.")
    wheel_headers = {}
    for line in wheel_text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            wheel_headers.setdefault(key.strip().lower(), value.strip())
    if not wheel_headers.get("wheel-version", "").startswith("1."):
        raise UpdateError("The release wheel uses an unsupported wheel format version.")
    if wheel_headers.get("root-is-purelib", "").lower() != "true":
        raise UpdateError("The release wheel is not a purelib wheel.")
    if wheel_headers.get("tag", "") != "py3-none-any":
        raise UpdateError("The release wheel is not the expected py3-none-any wheel.")
    if not record_text.strip():
        raise UpdateError("The release wheel has an empty RECORD.")
    requires = tuple(str(item) for item in metadata.get_all("Requires-Dist", []))
    return WheelInfo(version=version, requires=requires, requires_python=requires_python)


def _normalize_requirement(requirement: str) -> str:
    return " ".join(str(requirement).split())


def _requirements_changed(previous, current) -> bool:
    old = sorted(_normalize_requirement(item) for item in (previous or []))
    new = sorted(_normalize_requirement(item) for item in (current or []))
    return old != new


def _base_requirements_changed(previous, current) -> bool:
    """Compare only the requirements every install gets (those not gated on an extra).

    Extras changes (for example the 0.20 ``all`` union) do not alter what an offline
    ``--no-deps`` wheel replacement needs; the new defaults are reported by
    ``install_profile.upgrade_report`` instead of being fetched silently.
    """
    def base(items):
        for item in items or ():
            marker = str(item).partition(";")[2].strip()
            if re.search(r"\bextra\s*==", marker):
                try:
                    try:
                        from packaging.markers import Marker
                    except ImportError:
                        from pip._vendor.packaging.markers import Marker
                    if not Marker(marker).evaluate({"extra": ""}):
                        continue
                except Exception:
                    pass  # Unknown or invalid marker: retain the offline safety check.
            yield item
    return _requirements_changed(base(previous), base(current))


# ---------------------------------------------------------------------------
# Staging and cache locking
# ---------------------------------------------------------------------------

def _default_cache_dir() -> Path:
    root = os.environ.get("XDG_CACHE_HOME")
    base = Path(root) if root else Path.home() / ".cache"
    return base / "palimpsest" / "updates"


def _resolve_cache_dir(cache_dir) -> Path:
    path = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
    if path.is_symlink():
        raise UpdateError("The update cache directory must not be a symbolic link.")
    if path.exists() and not path.is_dir():
        raise UpdateError("The update cache path is not a directory.")
    return path


def _ensure_cache_dir(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise UpdateError("The update cache directory cannot be created or written.") from None
    if path.is_symlink() or not path.is_dir():
        raise UpdateError("The update cache directory is not a safe directory.")


def _current_uid() -> int:
    getter = getattr(os, "geteuid", None)
    return getter() if getter is not None else -1


def _lock_identity_problem(info, uid: int | None = None) -> str | None:
    """Describe why an opened lock file is unsafe to trust, or None."""
    uid = _current_uid() if uid is None else uid
    if not stat.S_ISREG(info.st_mode):
        return "The update lock is not a regular file."
    if uid >= 0 and info.st_uid != uid:
        return "The update lock is owned by another user."
    if getattr(info, "st_nlink", 1) != 1:
        return "The update lock has unsafe hard links."
    if stat.S_IMODE(info.st_mode) & 0o077:
        return "The update lock has unsafe permissions."
    return None


def _prepare_lock_parent(lock_path: Path) -> None:
    parent = Path(lock_path).parent
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise UpdateError("The update lock directory cannot be created safely.") from None
    _check_lock_directory(parent)


def _check_lock_directory(path: Path, *, secure: bool = False) -> None:
    """Verify (without following symlinks) that a directory is safe to trust."""
    if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):  # pragma: no cover - Windows
        if path.is_symlink() or not path.is_dir():
            raise UpdateError("The update lock directory is not a safe directory.")
        return
    flags = os.O_RDONLY | os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise UpdateError("The update lock directory is not a safe directory.") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode):
            raise UpdateError("The update lock directory is not a safe directory.")
        if info.st_uid != _current_uid():
            raise UpdateError("The update lock directory is owned by another user.")
        if stat.S_IMODE(info.st_mode) & 0o002:
            raise UpdateError("The update lock directory is world-writable.")
        if secure:
            try:
                os.fchmod(descriptor, 0o700)
            except OSError:  # pragma: no cover - defensive
                raise UpdateError("The update lock directory cannot be secured.") from None
    finally:
        os.close(descriptor)


def _open_lock(lock_path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError:
        raise UpdateError("The update lock cannot be opened safely.") from None
    try:
        problem = _lock_identity_problem(os.fstat(descriptor))
    except OSError:  # pragma: no cover - defensive
        os.close(descriptor)
        raise UpdateError("The update lock cannot be inspected safely.") from None
    if problem:
        os.close(descriptor)
        raise UpdateError(problem)
    try:
        os.fchmod(descriptor, 0o600)
    except (AttributeError, OSError):  # pragma: no cover - platform specific
        pass
    return descriptor


def _lock_root() -> Path:
    """A per-user, owner-private directory independent of any cache path."""
    uid = _current_uid()
    name = f"palimpsest-update-locks-{uid if uid >= 0 else 'user'}"
    root = Path(tempfile.gettempdir()) / name
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise UpdateError("The update lock directory cannot be created safely.") from None
    _check_lock_directory(root, secure=True)
    return root


def _environment_lock_path(prefix=None) -> Path:
    target = Path(prefix).resolve() if prefix is not None else _venv_prefix()
    digest = hashlib.sha256(str(target).encode("utf-8")).hexdigest()[:32]
    return _lock_root() / f"venv-{digest}.lock"


@contextlib.contextmanager
def _exclusive_lock(lock_path: Path, *, message: str | None = None):
    lock_path = Path(lock_path)
    _prepare_lock_parent(lock_path)
    descriptor = _open_lock(lock_path)
    acquired = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                raise UpdateError(message or "Another Palimpsest update is already running "
                                  "for this environment or cache directory.") from None
        elif msvcrt is not None:  # pragma: no cover - Windows
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                raise UpdateError(message or "Another Palimpsest update is already running "
                                  "for this environment or cache directory.") from None
        else:  # pragma: no cover - unsupported platform
            acquired = True
        yield
    finally:
        if acquired and fcntl is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:  # pragma: no cover
                pass
        elif acquired and msvcrt is not None:  # pragma: no cover - Windows
            try:
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(descriptor)


def _verify_staged_files(target: Path, wheel_name: str, version: str,
                         wheel_digest: str, wheel_size: int,
                         manifest_digest: str, manifest_size: int) -> StagedWheel | None:
    """Re-verify a cached release against the canonical asset digest *and* length."""
    wheel = target / wheel_name
    manifest_path = target / "SHA256SUMS"
    if (not wheel.is_file() or wheel.is_symlink() or not manifest_path.is_file()
            or manifest_path.is_symlink()):
        return None
    try:
        if manifest_path.stat().st_size != manifest_size:
            return None
        data = manifest_path.read_bytes()
    except OSError:
        return None
    if len(data) != manifest_size or hashlib.sha256(data).hexdigest() != manifest_digest:
        return None
    try:
        entries = _parse_manifest(data, wheel_name)
    except UpdateError:
        return None
    if entries.get(wheel_name) != wheel_digest:
        return None
    try:
        if wheel.stat().st_size != wheel_size or _sha256_file(wheel) != wheel_digest:
            return None
        info = _inspect_wheel(wheel, version)
    except (UpdateError, OSError):
        return None
    return StagedWheel(path=wheel, manifest=manifest_path, sha256=wheel_digest, info=info)


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _stage_release(release: Release, assets: dict, cache_dir: Path, *, rollback: bool) -> StagedWheel:
    parent = Path(cache_dir) / ("rollback" if rollback else "")
    if rollback:
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            raise UpdateError("The verified release cannot be staged in the update cache.") from None
        if parent.is_symlink() or not parent.is_dir():
            raise UpdateError("The update staging directory is not a safe directory.")
        try:
            os.chmod(parent, 0o700)
        except OSError:
            raise UpdateError("The verified release cannot be staged in the update cache.") from None
    target = parent / f"v{release.version}"
    if parent.is_symlink() or target.is_symlink():
        raise UpdateError("The update staging directory must not be a symbolic link.")
    try:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise UpdateError("The verified release cannot be staged in the update cache.") from None
    wheel_name = _wheel_name(release.version)
    wheel_asset = assets["wheel"]
    manifest_asset = assets["manifest"]
    cached = _verify_staged_files(target, wheel_name, release.version,
                                  wheel_asset["digest"], wheel_asset["size"],
                                  manifest_asset["digest"], manifest_asset["size"])
    if cached is not None:
        return cached

    wheel_temp = manifest_temp = None
    try:
        manifest_bytes = _http_bytes(manifest_asset["browser_download_url"],
                                     limit=MAX_MANIFEST_BYTES)
        if (len(manifest_bytes) != manifest_asset["size"]
                or hashlib.sha256(manifest_bytes).hexdigest() != manifest_asset["digest"]):
            raise UpdateError("The release checksum manifest failed SHA-256 verification.")
        entries = _parse_manifest(manifest_bytes, wheel_name)
        if entries[wheel_name] != wheel_asset["digest"]:
            raise UpdateError("The release checksum manifest does not match the wheel asset digest.")
        descriptor, manifest_temp = tempfile.mkstemp(prefix=".SHA256SUMS-", dir=target)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(manifest_bytes)
        os.chmod(manifest_temp, 0o600)

        descriptor, wheel_temp = tempfile.mkstemp(prefix=".wheel-", dir=target)
        os.close(descriptor)
        _http_download(wheel_asset["browser_download_url"], wheel_temp,
                       limit=MAX_WHEEL_BYTES, expected_size=wheel_asset["size"],
                       deadline=time.monotonic() + DOWNLOAD_DEADLINE)
        if _sha256_file(Path(wheel_temp)) != wheel_asset["digest"]:
            raise UpdateError("The release wheel failed SHA-256 verification.")
        info = _inspect_wheel(Path(wheel_temp), release.version)
        os.chmod(wheel_temp, 0o600)
        os.replace(manifest_temp, target / "SHA256SUMS")
        manifest_temp = None
        os.replace(wheel_temp, target / wheel_name)
        wheel_temp = None
        return StagedWheel(path=target / wheel_name, manifest=target / "SHA256SUMS",
                           sha256=wheel_asset["digest"], info=info)
    finally:
        for leftover in (wheel_temp, manifest_temp):
            if leftover is not None:
                try:
                    Path(leftover).unlink(missing_ok=True)
                except OSError:  # pragma: no cover - defensive
                    pass


# ---------------------------------------------------------------------------
# pip install, verification and rollback
# ---------------------------------------------------------------------------

def _run(command: list[str], *, timeout: float):
    try:
        # Output is captured only for the exit status; it is never echoed because
        # pip can print untrusted stored URLs and credentials.
        return subprocess.run(command, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              env=_subprocess_env(), check=False)
    except (OSError, subprocess.SubprocessError):
        raise UpdateError("A required local command could not be executed safely.") from None


def _install_wheel(interpreter: str, wheel, sha256: str, *, force: bool = False) -> None:
    """Install exactly one wheel, pinned by digest, from a private requirements file."""
    wheel = Path(wheel)
    if not isinstance(sha256, str) or not _HEX64_RE.fullmatch(sha256):
        raise UpdateError("The staged wheel digest is not a valid SHA-256 value.")
    digest = sha256.lower()
    if _sha256_file(wheel) != digest:
        raise UpdateError("The staged wheel changed before installation; refusing to install it.")
    requirement = f"palimpsest-memory @ {wheel.resolve().as_uri()} --hash=sha256:{digest}\n"
    descriptor = None
    requirement_path = None
    try:
        descriptor, requirement_path = tempfile.mkstemp(prefix="palimpsest-requirement-",
                                                        suffix=".txt")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            handle.write(requirement)
        os.chmod(requirement_path, 0o600)
        command = [interpreter, "-I", "-m", "pip", "--isolated", "install"]
        if force:
            command.append("--force-reinstall")
        command += ["--no-deps", "--no-index", "--no-cache-dir", "--no-input",
                    "--disable-pip-version-check", "--require-hashes",
                    "-r", requirement_path]
        result = _run(command, timeout=600)
    finally:
        if descriptor is not None:  # pragma: no cover - only on early failure
            os.close(descriptor)
        if requirement_path is not None:
            try:
                Path(requirement_path).unlink(missing_ok=True)
            except OSError:  # pragma: no cover - defensive
                pass
    if result.returncode != 0:
        # Deliberately omit pip's output: it can echo untrusted stored URLs.
        raise UpdateError("pip could not install the verified wheel.")


def _run_pip_check(interpreter: str, *, phase: str) -> None:
    result = _run([interpreter, "-I", "-m", "pip", "--isolated", "check", "--disable-pip-version-check"],
                  timeout=120)
    if result.returncode != 0:
        if phase == "before":
            raise UpdateError("pip check reports an inconsistent environment before the update; "
                              "no changes were made.")
        raise UpdateError("pip check failed after installing the new wheel.")


def _verify_installation(interpreter: str, expected_version: str, scratch_dir) -> None:
    # An isolated interpreter excludes the caller's cwd and PYTHONPATH. Confirm
    # both the metadata and resolved import belong to the target environment.
    version_result = _run([
        interpreter, "-I", "-c",
        "import importlib.metadata as m, palimpsest, sys; from pathlib import Path; "
        "d=m.distribution('palimpsest-memory'); origin=Path(palimpsest.__file__).resolve(); "
        "assert origin.is_relative_to(Path(sys.prefix).resolve()); "
        "assert origin == Path(d.locate_file('palimpsest/__init__.py')).resolve(); print(d.version)",
    ], timeout=60)
    if version_result.returncode != 0 or version_result.stdout.strip() != expected_version:
        raise UpdateError(f"Could not verify Palimpsest {expected_version} in the target environment.")
    script = Path(interpreter).with_name("palimpsest-cli")
    if not script.is_file() and os.name == "nt":
        script = script.with_suffix(".exe")
    if not script.is_file() or script.is_symlink():
        raise UpdateError("The installed palimpsest-cli entry point is missing.")
    scratch = Path(scratch_dir)
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="smoke-", dir=scratch) as smoke:
        database = Path(smoke) / "smoke.sqlite3"
        cli_result = _run([str(script), "--db", str(database), "health"], timeout=120)
        if cli_result.returncode != 0:
            raise UpdateError("The installed palimpsest-cli health check failed.")
        try:
            payload = json.loads(cli_result.stdout)
        except ValueError:
            raise UpdateError("The installed palimpsest-cli did not report JSON health.") from None
        if not isinstance(payload, dict) or payload.get("engine") != "Palimpsest":
            raise UpdateError("The installed palimpsest-cli did not report the Palimpsest engine.")
    _run_pip_check(interpreter, phase="after")


def _restore_previous(interpreter: str, wheel, sha256: str, version: str,
                      scratch_dir) -> tuple[bool, str]:
    try:
        _install_wheel(interpreter, wheel, sha256, force=True)
        _verify_installation(interpreter, version, scratch_dir)
    except UpdateError as error:
        return False, str(error)
    return True, ""


def _apply_staged(interpreter: str, *, new_wheel, previous_wheel, target_version: str,
                  previous_version: str, scratch_dir, new_sha256: str,
                  previous_sha256: str) -> None:
    """Install and verify the new wheel, restoring the previous one on failure."""
    _run_pip_check(interpreter, phase="before")
    try:
        _install_wheel(interpreter, new_wheel, new_sha256)
    except UpdateError as error:
        restored, problem = _restore_previous(interpreter, previous_wheel, previous_sha256,
                                             previous_version, scratch_dir)
        if restored:
            raise UpdateError(f"Installing Palimpsest {target_version} failed: {error} "
                              f"The previous {previous_version} wheel was restored.") from None
        raise UpdateError(f"Installing Palimpsest {target_version} failed: {error} "
                          f"Rollback also failed ({problem}). Reinstall Palimpsest "
                          f"{previous_version} manually.") from None
    try:
        _verify_installation(interpreter, target_version, scratch_dir)
    except UpdateError as error:
        restored, problem = _restore_previous(interpreter, previous_wheel, previous_sha256,
                                             previous_version, scratch_dir)
        if restored:
            raise UpdateError(f"Verifying Palimpsest {target_version} failed: {error} "
                              f"The previous {previous_version} wheel was restored.") from None
        raise UpdateError(f"Verifying Palimpsest {target_version} failed: {error} "
                          f"Rollback failed ({problem}). Reinstall Palimpsest "
                          f"{previous_version} manually.") from None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _current_version(source: str | None, installed: str | None) -> str | None:
    return source if source is not None else installed


def _check_result(release: Release, source: str | None, installed: str | None) -> dict:
    latest = release.version
    current = _current_version(source, installed)
    if source is not None and _parse_version(source) > _parse_version(latest):
        available = False
        message = (f"The Palimpsest source version {source} is newer than the latest public "
                   f"release {latest}; no update is available.")
    elif installed is not None and _parse_version(installed) > _parse_version(latest):
        available = False
        message = (f"Installed Palimpsest {installed} is newer than the latest public release "
                   f"{latest}; no update is available.")
    elif current is not None and _parse_version(current) == _parse_version(latest):
        available = False
        message = f"Palimpsest {latest} is up to date with the latest public release."
    else:
        available = True
        label = current if current is not None else "not installed"
        message = f"Palimpsest {label} can be updated to {latest}."
    return {
        "ok": True,
        "check": True,
        "installed": installed,
        "source_version": source,
        "current": current,
        "latest": latest,
        "tag": release.tag,
        "update_available": available,
        "message": message,
    }


def _nothing_to_stage(release: Release, current: str | None) -> dict:
    return {
        "ok": True,
        "staged": None,
        "version": release.version,
        "latest": release.version,
        "tag": release.tag,
        "update_available": False,
        "message": (f"Palimpsest {current} is not older than the latest public release "
                    f"{release.version}; nothing was staged."),
    }


def _run_update(*, check: bool, stage_only: bool, cache_dir) -> dict:
    if check and stage_only:
        raise UpdateError("Choose either --check or --stage-only, not both.")
    _fetch_repository()
    release = _fetch_latest_release()
    latest = release.version
    source = _source_version()
    installed = _installed_version()

    if check:
        return _check_result(release, source, installed)

    if stage_only:
        current = _current_version(source, installed)
        if current is not None and _parse_version(latest) <= _parse_version(current):
            return _nothing_to_stage(release, current)
        cache = _resolve_cache_dir(cache_dir)
        _ensure_cache_dir(cache)
        with _exclusive_lock(cache / ".update.lock"):
            assets = _select_assets(
                _http_json(f"{API_ROOT}/repos/{REPOSITORY}/releases/{release.id}/assets"
                           f"?per_page={MAX_ASSETS}"), release)
            staged = _stage_release(release, assets, cache, rollback=False)
        return {
            "ok": True,
            "staged": str(staged.path),
            "version": release.version,
            "latest": release.version,
            "tag": release.tag,
            "sha256": staged.sha256,
            "update_available": True,
            "message": f"Verified Palimpsest {release.version} wheel staged for later use.",
        }

    if installed is not None:
        if _parse_version(latest) == _parse_version(installed):
            return {
                "ok": True,
                "updated": False,
                "previous": installed,
                "installed": installed,
                "latest": latest,
                "tag": release.tag,
                "rollback_wheel": None,
                "message": f"Palimpsest {installed} is already the latest public release.",
            }
        if _parse_version(latest) < _parse_version(installed):
            raise UpdateError(f"Refusing to downgrade installed Palimpsest {installed} to the "
                              f"published release {latest}.")

    distribution, installed = _apply_preflight()
    installed_digest = _installed_archive_sha256(distribution)
    if installed_digest is None:  # pragma: no cover - preflight already refuses
        raise UpdateError("Refusing to update: the installed wheel has no verifiable archive "
                          "digest. Use --stage-only.")
    cache = _resolve_cache_dir(cache_dir)
    _ensure_cache_dir(cache)
    with _exclusive_lock(_environment_lock_path(),
                         message="Another Palimpsest update is already running for this "
                                 "virtual environment."), \
            _exclusive_lock(cache / ".update.lock"):
        assets = _select_assets(
            _http_json(f"{API_ROOT}/repos/{REPOSITORY}/releases/{release.id}/assets"
                       f"?per_page={MAX_ASSETS}"), release)
        staged = _stage_release(release, assets, cache, rollback=False)
        if _base_requirements_changed(distribution.requires or [], staged.info.requires):
            raise UpdateError("Refusing to update: the wheel changes dependency requirements, "
                              "which cannot be satisfied by an offline no-dependencies install. "
                              "Use --stage-only and install dependencies deliberately.")
        _requires_python_ok(staged.info.requires_python, sys.version_info)
        try:
            previous_release = _fetch_release_by_tag(installed)
            previous_assets = _select_assets(
                _http_json(f"{API_ROOT}/repos/{REPOSITORY}/releases/{previous_release.id}/assets"
                           f"?per_page={MAX_ASSETS}"), previous_release)
        except UpdateError:
            raise UpdateError(f"No verified public rollback wheel is available for installed "
                              f"version {installed}; refusing to change the runtime. Install a "
                              f"published wheel first or use --stage-only.") from None
        previous = _stage_release(previous_release, previous_assets, cache, rollback=True)
        if installed_digest != previous.sha256:
            raise UpdateError(f"Refusing to update: the installed Palimpsest {installed} wheel "
                              f"does not match the published {installed} release archive "
                              f"(SHA-256 differs). It may be a custom build; it will not be "
                              f"replaced. Use --stage-only or install the published wheel first.")
        _apply_staged(_target_python(), new_wheel=staged.path,
                      new_sha256=staged.sha256, previous_wheel=previous.path,
                      previous_sha256=previous.sha256, target_version=latest,
                      previous_version=installed, scratch_dir=cache)
    from palimpsest import install_profile  # report only: nothing is fetched or installed

    return {
        "ok": True,
        "updated": True,
        "previous": installed,
        "installed": latest,
        "latest": latest,
        "tag": release.tag,
        "rollback_wheel": str(previous.path),
        "staged_wheel": str(staged.path),
        "message": f"Palimpsest was updated from {installed} to {latest}.",
        **install_profile.upgrade_report(install_profile.read_profile(_venv_prefix()),
                                         staged.info.requires, latest, wheel=staged.path),
    }


def run_update(*, check: bool = False, stage_only: bool = False,
               cache_dir: Path | None = None) -> dict:
    """Check, stage, or apply the latest stable public wheel.

    Raises UpdateError with a sanitized message on every refused or failed path.
    """
    try:
        return _run_update(check=check, stage_only=stage_only, cache_dir=cache_dir)
    except UpdateError:
        raise
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile,
            subprocess.SubprocessError, urllib.error.URLError):
        raise UpdateError("The update could not be completed; the installed runtime may already "
                          "have changed. Verify the installed version before retrying, and "
                          "reinstall the published wheel if it is unexpected.") from None