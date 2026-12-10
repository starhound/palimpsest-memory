"""Private, verified staging of canonical Palimpsest runtimes."""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

from . import updater as _updater

_VERSION_RE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")

# Aliases keep the release flow patchable in focused tests while delegating all
# repository, tag, asset, checksum and wheel inspection policy to the updater.
_fetch_repository = _updater._fetch_repository
_fetch_release_by_tag = _updater._fetch_release_by_tag
_select_assets = _updater._select_assets
_http_json = _updater._http_json
_stage_release = _updater._stage_release


def _fetch_release_assets(release):
    payload = _http_json(
        f"{_updater.API_ROOT}/repos/{_updater.REPOSITORY}/releases/{release.id}/assets"
        f"?per_page={_updater.MAX_ASSETS}"
    )
    return _select_assets(payload, release)


def _extract_wheel(wheel: Path, destination: Path) -> None:
    """Extract inspected wheel members without invoking an archive command."""
    destination.mkdir(mode=0o700)
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            _updater._safe_zip_member(member.filename)
            target = destination.joinpath(*member.filename.split("/"))
            if member.is_dir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Refuse links and special files even though the wheel inspector
            # already rejects links; only regular files are meaningful here.
            mode = (member.external_attr >> 16) & 0o170000
            if mode not in (0, 0o100000):
                raise _updater.UpdateError("The verified wheel contains an unsupported file type.")
            with archive.open(member, "r") as source, target.open("xb") as output:
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)
            os.chmod(target, 0o600)


def _distro_python_version():
    try:
        result = subprocess.run(
            ["/usr/bin/python3", "-I", "-S", "-B", "-c",
             "import sqlite3,sys; print('.'.join(map(str,sys.version_info[:3])))"],
            cwd="/", env={}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _updater.UpdateError("Distro Python with SQLite is unavailable.") from exc
    version = result.stdout.strip()
    if _VERSION_RE.fullmatch(version) is None:
        raise _updater.UpdateError("Cannot identify distro Python for the verified runtime.")
    return tuple(map(int, version.split(".")))


@contextlib.contextmanager
def verified_backend_runtimes(versions: tuple[str, ...]):
    """Yield digest-to-directory mappings for explicitly requested releases.

    All wheel bytes and extracted trees live under one private temporary root;
    they cease to exist when the context exits.
    """
    if not isinstance(versions, tuple) or not 1 <= len(versions) <= 2:
        raise _updater.UpdateError("One or two explicit release versions are required.")
    if any(not isinstance(v, str) or len(v) > 64 or _VERSION_RE.fullmatch(v) is None for v in versions):
        raise _updater.UpdateError("A release version is malformed.")
    if len(set(versions)) != len(versions):
        raise _updater.UpdateError("Duplicate release versions are not allowed.")

    _fetch_repository()
    with tempfile.TemporaryDirectory(prefix="palimpsest-backend-runtimes-") as temporary:
        root = Path(temporary)
        os.chmod(root, 0o700)
        verified: dict[str, _updater.StagedWheel] = {}
        for version in versions:
            release = _fetch_release_by_tag(version)
            assets = _fetch_release_assets(release)
            staged = _stage_release(release, assets, root, rollback=False)
            if staged.info.version != version:
                raise _updater.UpdateError("The verified wheel version does not match the explicit release.")
            digest = staged.sha256
            if not isinstance(digest, str) or _updater._HEX64_RE.fullmatch(digest) is None:
                raise _updater.UpdateError("The verified wheel has no unique SHA-256 digest.")
            if digest in verified:
                raise _updater.UpdateError("Multiple requested releases have the same wheel digest.")
            verified[digest] = staged
        distro = _distro_python_version()
        result: dict[str, Path] = {}
        for digest, staged in verified.items():
            if not _updater._requires_python_ok(staged.info.requires_python, distro):
                raise _updater.UpdateError("The verified runtime is incompatible with distro Python.")
            extracted = root / f"runtime-{digest}"
            _extract_wheel(staged.path, extracted)
            result[digest] = extracted
        yield result
