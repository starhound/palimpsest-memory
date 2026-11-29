"""Contract tests for the fail-closed public wheel updater.

The network is replaced with an in-memory release service.  Isolated
virtual-environment tests exercise the real ``pip`` install, verification and
rollback path against locally built wheels; they never contact the network.
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import venv
import zipfile
from pathlib import Path
from unittest.mock import patch

from palimpsest import updater

API = "https://api.github.com/repos/starhound/palimpsest-memory"
TAG_BASE = "https://github.com/starhound/palimpsest-memory/releases/tag"
DOWNLOAD_BASE = "https://github.com/starhound/palimpsest-memory/releases/download"
DEPENDENCY = 'tomli>=2; python_version < "3.11"'


# ---------------------------------------------------------------------------
# Release fixtures
# ---------------------------------------------------------------------------

def _release(version="0.14.10", *, draft=False, prerelease=False, immutable=True,
             tag=None, html_url=None, release_id=460000001, published=True):
    tag = tag if tag is not None else f"v{version}"
    return {
        "url": f"{API}/releases/{release_id}",
        "id": release_id,
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        **({"immutable": immutable} if immutable is not None else {}),
        "html_url": html_url or f"{TAG_BASE}/{tag}",
        "published_at": "2026-11-28T21:51:49Z" if published else None,
    }


_MISSING = object()


def _asset(version, name, data, *, tag=None, digest=_MISSING, size=None, url=None,
           state="uploaded"):
    tag = tag if tag is not None else f"v{version}"
    if digest is _MISSING:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
    return {
        "name": name,
        "size": len(data) if size is None else size,
        "state": state,
        "digest": digest,
        "browser_download_url": url or f"{DOWNLOAD_BASE}/{tag}/{name}",
    }


def _manifest(version, wheel_bytes, *, extra=b"", wheel_digest=None, wheel_name=None):
    wheel_name = wheel_name or f"palimpsest_memory-{version}-py3-none-any.whl"
    digest = wheel_digest or hashlib.sha256(wheel_bytes).hexdigest()
    lines = [
        f"{'a' * 64}  palimpsest-memory-linux-amd64.tar.gz",
        f"{digest}  {wheel_name}",
        f"{'b' * 64}  palimpsest_memory-{version}.tar.gz",
    ]
    return ("\n".join(lines) + "\n").encode() + extra


def _record_lines(names):
    return "".join(f"{name},,\n" for name in names)


def _wheel_files(version, *, requires=(DEPENDENCY,), requires_python=">=3.10",
                 package="__version__ = %r\n"):
    dist_info = f"palimpsest_memory-{version}.dist-info"
    metadata = [
        "Metadata-Version: 2.1",
        "Name: palimpsest-memory",
        f"Version: {version}",
        f"Requires-Python: {requires_python}",
        *(f"Requires-Dist: {item}" for item in requires),
        "",
        "A deterministic memory engine.",
        "",
    ]
    wheel = [
        "Wheel-Version: 1.0",
        "Generator: palimpsest-tests",
        "Root-Is-Purelib: true",
        "Tag: py3-none-any",
        "",
    ]
    files = {
        "palimpsest/__init__.py": (package % version).encode(),
        "palimpsest/cli.py": (
            "import json, sys\n"
            "def main():\n"
            "    print(json.dumps({'engine': 'Palimpsest', 'status': 'ok'}))\n"
            "    return 0\n"
        ).encode(),
        f"{dist_info}/METADATA": ("\n".join(metadata)).encode(),
        f"{dist_info}/WHEEL": ("\n".join(wheel)).encode(),
        f"{dist_info}/entry_points.txt": (
            "[console_scripts]\npalimpsest-cli = palimpsest.cli:main\n"
        ).encode(),
    }
    return files, dist_info


def build_wheel(path, version, **kwargs):
    files, dist_info = _wheel_files(version, **kwargs)
    records = {}
    for name, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        records[name] = f"{name},sha256={digest},{len(data)}"
    record_name = f"{dist_info}/RECORD"
    record_body = "\n".join(records[name] for name in sorted(records)) + f"\n{record_name},,\n"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr(record_name, record_body.encode())
    return Path(path)


class FakeReleaseService:
    """Minimal anonymous release API that answers exact URLs only."""

    def __init__(self, *, repo_id=1475698456, full_name="starhound/palimpsest-memory",
                 private=False):
        self.json = {
            f"{API}": {"id": repo_id, "full_name": full_name, "private": private},
        }
        self.bytes = {}
        self.downloads = {}
        self.calls = []

    def add_release(self, version, wheel_bytes, *, release=None, assets=None,
                    manifest=None, wheel_data=None, include_all_assets=True,
                    latest=False, release_id=None):
        release = release or _release(version, release_id=release_id or 460000001 + self._sequence())
        release.setdefault("id", 460000001 + self._sequence())
        rid = release["id"]
        tag = release.get("tag_name") or f"v{version}"
        self.json[f"{API}/releases/tags/{tag}"] = release
        if latest:
            self.json[f"{API}/releases/latest"] = release
        wheel_name = f"palimpsest_memory-{version}-py3-none-any.whl"
        manifest_bytes = manifest if manifest is not None else _manifest(version, wheel_bytes)
        wheel_payload = wheel_data if wheel_data is not None else wheel_bytes
        if assets is None:
            assets = [
                _asset(version, wheel_name, wheel_payload, tag=tag),
                _asset(version, "SHA256SUMS", manifest_bytes, tag=tag),
            ]
            if include_all_assets:
                assets += [
                    _asset(version, f"palimpsest_memory-{version}.tar.gz", b"sdist", tag=tag),
                    _asset(version, "palimpsest-memory-linux-amd64.tar.gz", b"image", tag=tag),
                ]
        self.json[f"{API}/releases/{rid}/assets?per_page=100"] = assets
        for asset in assets:
            if isinstance(asset, dict) and isinstance(asset.get("browser_download_url"), str):
                name = asset.get("name")
                if name == wheel_name:
                    self.downloads[asset["browser_download_url"]] = wheel_payload
                elif name == "SHA256SUMS":
                    self.bytes[asset["browser_download_url"]] = manifest_bytes
        return release

    def _sequence(self):
        self._ids = getattr(self, "_ids", 460000000) + 1
        return self._ids

    def register_latest(self, release):
        self.json[f"{API}/releases/latest"] = release

    def fetch_json(self, url):
        self.calls.append(("json", url))
        if url not in self.json:
            raise updater.UpdateError("release lookup failed")
        return json.loads(json.dumps(self.json[url]))

    def fetch_bytes(self, url, *, limit):
        self.calls.append(("bytes", url))
        if url not in self.bytes:
            raise updater.UpdateError("release download failed")
        data = self.bytes[url]
        if len(data) > limit:
            raise updater.UpdateError("release file is larger than the allowed limit")
        return data

    def fetch_download(self, url, destination, *, limit, expected_size, deadline):
        self.calls.append(("download", url))
        if url not in self.downloads:
            raise updater.UpdateError("release download failed")
        data = self.downloads[url]
        if len(data) > limit or len(data) != expected_size:
            raise updater.UpdateError("release file has an unexpected size")
        Path(destination).write_bytes(data)

    def patch(self):
        return patch.multiple(updater, _http_json=self.fetch_json,
                              _http_bytes=self.fetch_bytes,
                              _http_download=self.fetch_download)


def fake_release(version="0.14.10", wheel=None, **release_kwargs):
    wheel = wheel if wheel is not None else f"wheel-{version}".encode()
    service = FakeReleaseService()
    release = service.add_release(version, wheel, latest=True,
                                  **release_kwargs)
    return service


class FakeDist:
    def __init__(self, version="0.14.9", *, requires=(DEPENDENCY,), editable=False,
                 direct_url="missing", archive_sha256=None, installer="pip",
                 wheel_text="Wheel-Version: 1.0\n", locate_root=None, init_exists=True):
        if archive_sha256 is not None:
            direct_url = {"url": "file:///tmp/palimpsest_memory.whl",
                          "archive_info": {"hash": f"sha256={archive_sha256}"}}
        self.version = version
        self.requires = list(requires)
        self.editable = editable
        self.direct_url = direct_url
        self.installer = installer
        self.wheel_text = wheel_text
        self.locate_root = Path(locate_root) if locate_root else None
        self.init_exists = init_exists

    def read_text(self, name):
        if name == "direct_url.json":
            if self.editable:
                return json.dumps({"url": "file:///repo", "dir_info": {"editable": True}})
            if self.direct_url == "missing":
                return None
            return self.direct_url if isinstance(self.direct_url, str) else json.dumps(self.direct_url)
        if name == "INSTALLER":
            return self.installer
        if name == "WHEEL":
            return self.wheel_text
        return None

    def locate_file(self, path):
        root = self.locate_root or Path(sys.prefix) / "lib" / "python3" / "site-packages"
        return root / str(path)


class UpdaterTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="palimpsest-updater-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cache = self.tmp / "cache"

    def run_update(self, service, *, check=False, stage_only=False, installed="0.14.9",
                   source=None, dist=None):
        patches = [service.patch(),
                   patch.object(updater, "_installed_version", return_value=installed),
                   patch.object(updater, "_source_version", return_value=source)]
        if dist is not None:
            patches.append(patch.object(updater, "_installed_distribution", return_value=dist))
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            return updater.run_update(check=check, stage_only=stage_only, cache_dir=self.cache)

    def wheel_payload(self, version="0.14.10", **kwargs):
        path = build_wheel(self.tmp / f"build-{version}.whl", version, **kwargs)
        return path.read_bytes()


# ---------------------------------------------------------------------------
# Read-only check
# ---------------------------------------------------------------------------

class CheckTests(UpdaterTestCase):
    def test_check_reports_current_and_latest_without_writing(self):
        service = fake_release("0.14.10")
        result = self.run_update(service, check=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["installed"], "0.14.9")
        self.assertEqual(result["latest"], "0.14.10")
        self.assertTrue(result["update_available"])
        self.assertFalse(self.cache.exists(), "check must not create the cache directory")
        self.assertNotIn("bytes", {kind for kind, _ in service.calls})
        self.assertNotIn("download", {kind for kind, _ in service.calls})

    def test_check_reports_up_to_date(self):
        service = fake_release("0.14.9")
        result = self.run_update(service, check=True, installed="0.14.9")
        self.assertTrue(result["ok"])
        self.assertFalse(result["update_available"])
        self.assertIn("up to date", result["message"].lower())

    def test_check_does_not_propose_update_when_source_is_newer(self):
        service = fake_release("0.14.10")
        result = self.run_update(service, check=True, installed="0.14.9", source="0.14.11")
        self.assertTrue(result["ok"])
        self.assertFalse(result["update_available"])
        self.assertIn("newer", result["message"].lower())

    def test_check_reports_installed_newer_than_public_release(self):
        service = fake_release("0.14.9")
        result = self.run_update(service, check=True, installed="0.14.11")
        self.assertTrue(result["ok"])
        self.assertFalse(result["update_available"])
        self.assertIn("newer", result["message"].lower())

    def test_check_rejects_a_mutable_or_draft_release(self):
        for kwargs, expected in (({"immutable": False}, "immutable"),
                                 ({"immutable": None}, "immutable"),
                                 ({"draft": True}, "stable"),
                                 ({"prerelease": True}, "stable")):
            with self.subTest(kwargs=kwargs):
                service = FakeReleaseService()
                release = _release("0.14.10", **kwargs)
                service.register_latest(release)
                with self.assertRaises(updater.UpdateError) as caught:
                    self.run_update(service, check=True)
                self.assertIn(expected, str(caught.exception).lower())

    def test_check_rejects_non_stable_tags(self):
        for tag in ("0.14.10", "v0.14", "v0.14.10-rc.1", "v01.2.3", "v0.14.10.1",
                    "v0.14.10/evil"):
            with self.subTest(tag=tag):
                service = FakeReleaseService()
                release = _release(tag=tag, html_url=f"{TAG_BASE}/{tag}")
                release["tag_name"] = tag
                service.register_latest(release)
                with self.assertRaises(updater.UpdateError):
                    self.run_update(service, check=True, installed="0.14.9")

    def test_check_rejects_wrong_repository_identity(self):
        for repo in ({"id": 1}, {"id": 1475698456, "full_name": "evil/palimpsest-memory",
                                 "private": False},
                     {"id": 1475698456, "full_name": "starhound/palimpsest-memory",
                      "private": True}):
            with self.subTest(repo=repo):
                service = FakeReleaseService()
                service.json[API] = repo
                service.register_latest(_release("0.14.10"))
                with self.assertRaises(updater.UpdateError) as caught:
                    self.run_update(service, check=True)
                self.assertIn("repository", str(caught.exception).lower())

    def test_check_rejects_wrong_release_url(self):
        service = FakeReleaseService()
        release = _release("0.14.10", html_url="https://github.com/evil/repo/releases/tag/v0.14.10")
        service.register_latest(release)
        with self.assertRaises(updater.UpdateError):
            self.run_update(service, check=True)


# ---------------------------------------------------------------------------
# Manifest and asset validation
# ---------------------------------------------------------------------------

class AssetTests(UpdaterTestCase):
    def stage(self, service, *, installed="0.14.9", source=None):
        return self.run_update(service, stage_only=True, installed=installed, source=source)

    def test_stage_rejects_duplicate_wheel_assets(self):
        service = fake_release("0.14.10")
        release = service.json[f"{API}/releases/latest"]
        wheel = service.downloads[f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"]
        duplicated = [_asset("0.14.10", "palimpsest_memory-0.14.10-py3-none-any.whl", wheel),
                      _asset("0.14.10", "palimpsest_memory-0.14.10-py3-none-any.whl", wheel),
                      _asset("0.14.10", "SHA256SUMS", _manifest("0.14.10", wheel))]
        service.json[f"{API}/releases/{release['id']}/assets?per_page=100"] = duplicated
        with self.assertRaises(updater.UpdateError) as caught:
            self.stage(service)
        self.assertIn("duplicate", str(caught.exception).lower())

    def test_stage_rejects_unsafe_asset_names_and_locations(self):
        cases = [
            ("../palimpsest_memory-0.14.10-py3-none-any.whl", "name"),
            ("palimpsest_memory-0.14.10-py3-none-any.whl/../evil", "name"),
            ("palimpsest_memory-0.14.10-py3-none-any.whl", "url"),
        ]
        for name, broken in cases:
            with self.subTest(name=name, broken=broken):
                service = fake_release("0.14.10")
                release = service.json[f"{API}/releases/latest"]
                wheel = service.downloads[f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"]
                manifest = _manifest("0.14.10", wheel)
                wheel_asset = _asset("0.14.10", name, wheel)
                if broken == "url":
                    wheel_asset["browser_download_url"] = "https://evil.example/wheel.whl"
                assets = [wheel_asset, _asset("0.14.10", "SHA256SUMS", manifest)]
                service.json[f"{API}/releases/{release['id']}/assets?per_page=100"] = assets
                with self.assertRaises(updater.UpdateError):
                    self.stage(service)

    def test_stage_rejects_missing_or_malformed_digest(self):
        for digest in (None, "md5:abc", "sha256:xyz", "sha256:" + "A" * 64):
            with self.subTest(digest=digest):
                service = fake_release("0.14.10")
                release = service.json[f"{API}/releases/latest"]
                wheel = service.downloads[f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"]
                manifest = _manifest("0.14.10", wheel)
                assets = [_asset("0.14.10", "palimpsest_memory-0.14.10-py3-none-any.whl", wheel,
                                 digest=digest),
                          _asset("0.14.10", "SHA256SUMS", manifest)]
                service.json[f"{API}/releases/{release['id']}/assets?per_page=100"] = assets
                with self.assertRaises(updater.UpdateError):
                    self.stage(service)

    def test_stage_rejects_oversized_wheel_asset(self):
        service = fake_release("0.14.10")
        release = service.json[f"{API}/releases/latest"]
        wheel = service.downloads[f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"]
        manifest = _manifest("0.14.10", wheel)
        assets = [_asset("0.14.10", "palimpsest_memory-0.14.10-py3-none-any.whl", wheel,
                         size=updater.MAX_WHEEL_BYTES + 1),
                  _asset("0.14.10", "SHA256SUMS", manifest)]
        service.json[f"{API}/releases/{release['id']}/assets?per_page=100"] = assets
        with self.assertRaises(updater.UpdateError):
            self.stage(service)
        self.assertFalse(any(kind == "download" for kind, _ in service.calls))

    def test_manifest_rejects_duplicate_entries(self):
        wheel = self.wheel_payload()
        name = "palimpsest_memory-0.14.10-py3-none-any.whl"
        digest = hashlib.sha256(wheel).hexdigest()
        data = f"{digest}  {name}\n{digest}  {name}\n".encode()
        with self.assertRaises(updater.UpdateError):
            updater._parse_manifest(data, name)

    def test_manifest_rejects_traversal_and_absolute_names(self):
        wheel = self.wheel_payload()
        digest = hashlib.sha256(wheel).hexdigest()
        for bad in ("../wheel.whl", "/etc/passwd", "dir/wheel.whl", ".", "..",
                    "C:wheel.whl", "wheel.whl\x00evil"):
            with self.subTest(name=bad):
                data = f"{digest}  {bad}\n".encode()
                with self.assertRaises(updater.UpdateError):
                    updater._parse_manifest(data, "palimpsest_memory-0.14.10-py3-none-any.whl")

    def test_manifest_requires_exactly_one_matching_wheel_entry(self):
        name = "palimpsest_memory-0.14.10-py3-none-any.whl"
        with self.assertRaises(updater.UpdateError):
            updater._parse_manifest(b"", name)
        with self.assertRaises(updater.UpdateError):
            updater._parse_manifest(f"{'c' * 64}  other.whl\n".encode(), name)
        parsed = updater._parse_manifest(f"{'c' * 64}  {name}\n".encode(), name)
        self.assertEqual(parsed[name], "c" * 64)

    def test_manifest_accepts_binary_marker_and_single_space(self):
        name = "palimpsest_memory-0.14.10-py3-none-any.whl"
        parsed = updater._parse_manifest(f"{'d' * 64} *{name}\n".encode(), name)
        self.assertEqual(parsed[name], "d" * 64)
        parsed = updater._parse_manifest(f"{'e' * 64} {name}\n".encode(), name)
        self.assertEqual(parsed[name], "e" * 64)

    def test_manifest_rejects_non_utf8_and_bad_hash(self):
        name = "palimpsest_memory-0.14.10-py3-none-any.whl"
        for data in (b"\xff\xfe\x00", f"{'g' * 64}  {name}\n".encode(),
                     f"{'a' * 63}  {name}\n".encode(), b"not a manifest\n"):
            with self.subTest(data=data):
                with self.assertRaises(updater.UpdateError):
                    updater._parse_manifest(data, name)

    def test_stage_rejects_manifest_wheel_hash_mismatch(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10")
        service.add_release("0.14.10", wheel,
                            manifest=_manifest("0.14.10", b"other-bytes"),
                            include_all_assets=True, latest=True)
        with self.assertRaises(updater.UpdateError) as caught:
            self.stage(service, installed=None)
        self.assertIn("manifest", str(caught.exception).lower())

    def test_stage_rejects_downloaded_wheel_corruption(self):
        expected = self.wheel_payload()
        service = fake_release("0.14.10", wheel=expected)
        url = f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"
        service.downloads[url] = b"corrupted" + expected[9:]
        with self.assertRaises(updater.UpdateError) as caught:
            self.stage(service, installed=None)
        self.assertIn("sha-256", str(caught.exception).lower())
        self.assertFalse((self.cache / "v0.14.10" / "palimpsest_memory-0.14.10-py3-none-any.whl").exists())

    def test_stage_rejects_tampered_manifest_bytes(self):
        service = fake_release("0.14.10")
        release = service.json[f"{API}/releases/latest"]
        wheel = service.downloads[f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"]
        manifest = _manifest("0.14.10", wheel)
        assets = [_asset("0.14.10", "palimpsest_memory-0.14.10-py3-none-any.whl", wheel),
                  _asset("0.14.10", "SHA256SUMS", manifest, digest="sha256:" + "f" * 64)]
        service.json[f"{API}/releases/{release['id']}/assets?per_page=100"] = assets
        with self.assertRaises(updater.UpdateError) as caught:
            self.stage(service)
        self.assertIn("sha-256", str(caught.exception).lower())

    def test_stage_rejects_a_release_without_a_manifest_asset(self):
        service = fake_release("0.14.10")
        release = service.json[f"{API}/releases/latest"]
        wheel = service.downloads[f"{DOWNLOAD_BASE}/v0.14.10/palimpsest_memory-0.14.10-py3-none-any.whl"]
        service.json[f"{API}/releases/{release['id']}/assets?per_page=100"] = [
            _asset("0.14.10", "palimpsest_memory-0.14.10-py3-none-any.whl", wheel)]
        with self.assertRaises(updater.UpdateError):
            self.stage(service)


# ---------------------------------------------------------------------------
# Wheel inspection
# ---------------------------------------------------------------------------

class WheelTests(UpdaterTestCase):
    def test_inspect_accepts_a_well_formed_wheel(self):
        path = build_wheel(self.tmp / "ok.whl", "0.14.10")
        info = updater._inspect_wheel(path, "0.14.10")
        self.assertEqual(info.version, "0.14.10")
        self.assertEqual(info.requires, (DEPENDENCY,))
        self.assertEqual(info.requires_python, ">=3.10")

    def test_inspect_rejects_wrong_identity(self):
        path = build_wheel(self.tmp / "wrong.whl", "0.14.10")
        for version in ("0.14.9", "0.14.100"):
            with self.subTest(version=version):
                with self.assertRaises(updater.UpdateError):
                    updater._inspect_wheel(path, version)

    def test_inspect_rejects_unsafe_members(self):
        path = self.tmp / "unsafe.whl"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("../evil.py", b"x")
            archive.writestr("palimpsest/__init__.py", b"x")
        with self.assertRaises(updater.UpdateError) as caught:
            updater._inspect_wheel(path, "0.14.10")
        self.assertIn("unsafe", str(caught.exception).lower())

    def test_inspect_rejects_symlinked_members(self):
        path = self.tmp / "link.whl"
        with zipfile.ZipFile(path, "w") as archive:
            info = zipfile.ZipInfo("palimpsest/__init__.py")
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, b"/etc/passwd")
        with self.assertRaises(updater.UpdateError):
            updater._inspect_wheel(path, "0.14.10")

    def test_inspect_rejects_missing_or_incompatible_metadata(self):
        cases = [
            {"requires_python": "<3.10"},
            {"requires_python": ">=3.10,<3.14"},
            {"requires_python": ">=3.10,!=3.14.*"},
            {"requires_python": "bogus >=3"},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                path = build_wheel(self.tmp / "meta.whl", "0.14.10", **kwargs)
                with self.assertRaises(updater.UpdateError):
                    updater._inspect_wheel(path, "0.14.10")

    def test_inspect_rejects_non_wheel_zip(self):
        path = self.tmp / "notwheel.whl"
        path.write_bytes(b"not a zip")
        with self.assertRaises(updater.UpdateError):
            updater._inspect_wheel(path, "0.14.10")


class VersionTests(unittest.TestCase):
    def test_version_parsing_is_strict_stable_semver(self):
        self.assertEqual(updater._parse_version("0.14.10"), (0, 14, 10))
        self.assertGreater(updater._parse_version("0.14.10"), updater._parse_version("0.14.9"))
        for bad in ("0.14", "v0.14.10", "0.14.10-rc.1", "00.14.10", "0.014.10",
                    "0.14.10.1", " 0.14.10", "0.14.10\n", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(updater.UpdateError):
                    updater._parse_version(bad)

    def test_python_requirement_checking(self):
        self.assertTrue(updater._requires_python_ok(">=3.10", (3, 14, 0)))
        self.assertTrue(updater._requires_python_ok(">=3.10,<4", (3, 14, 0)))
        self.assertFalse(updater._requires_python_ok(">=3.15", (3, 14, 0)))
        self.assertFalse(updater._requires_python_ok("==3.14.*", (3, 13, 0)))
        self.assertTrue(updater._requires_python_ok("~=3.14", (3, 14, 2)))
        self.assertFalse(updater._requires_python_ok("~=3.13.1", (3, 14, 0)))
        for bad in ("", ">=", ">=3.10;", ">=3.10,", "!!3.10"):
            with self.subTest(bad=bad):
                with self.assertRaises(updater.UpdateError):
                    updater._requires_python_ok(bad, (3, 14, 0))

    def test_dependency_requirements_must_match_exactly(self):
        self.assertFalse(updater._requirements_changed([DEPENDENCY], [DEPENDENCY]))
        self.assertTrue(updater._requirements_changed([DEPENDENCY], [DEPENDENCY, "mcp>=1.12,<2"]))
        self.assertTrue(updater._requirements_changed([DEPENDENCY], []))
        self.assertTrue(updater._requirements_changed([], ["tomli>=2"]))

    def test_source_version_reads_pyproject(self):
        package = Path(updater.__file__).resolve().parent
        pyproject = package.parent / "pyproject.toml"
        if pyproject.is_file():
            self.assertRegex(updater._source_version() or "", r"^\d+\.\d+\.\d+$")

    def test_installed_distribution_is_scoped_to_the_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory) / "site-packages"
            site.mkdir()
            info = site / "palimpsest_memory-9.9.9.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: palimpsest-memory\nVersion: 9.9.9\n")
            with patch.object(updater, "_site_packages", return_value=site):
                self.assertEqual(updater._installed_version(), "9.9.9")
            second = site / "palimpsest_memory-8.8.8.dist-info"
            second.mkdir()
            (second / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: palimpsest-memory\nVersion: 8.8.8\n")
            with patch.object(updater, "_site_packages", return_value=site):
                with self.assertRaises(updater.UpdateError):
                    updater._installed_version()


# ---------------------------------------------------------------------------
# Stage-only
# ---------------------------------------------------------------------------

class StageTests(UpdaterTestCase):
    def test_stage_only_writes_a_verified_wheel_and_never_runs_pip(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        with patch.object(updater, "_install_wheel") as install, \
             patch.object(updater, "_apply_preflight") as preflight:
            result = self.run_update(service, stage_only=True, installed=None)
        install.assert_not_called()
        preflight.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertEqual(result["version"], "0.14.10")
        staged = Path(result["staged"])
        self.assertEqual(staged.read_bytes(), wheel)
        self.assertEqual(result["sha256"], hashlib.sha256(wheel).hexdigest())
        self.assertTrue((self.cache / "v0.14.10" / "SHA256SUMS").is_file())
        if os.name == "posix":
            self.assertEqual(staged.stat().st_mode & 0o777, 0o600)

    def test_stage_only_is_available_for_source_and_system_deployments(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        with patch.object(updater, "_in_virtualenv", return_value=False), \
             patch.object(updater, "_installed_distribution", return_value=None):
            result = self.run_update(service, stage_only=True, installed=None, source="0.14.9")
        self.assertTrue(result["ok"])
        self.assertTrue(Path(result["staged"]).is_file())

    def test_stage_only_skips_staging_when_source_is_newer(self):
        service = fake_release("0.14.10")
        result = self.run_update(service, stage_only=True, installed=None, source="0.14.11")
        self.assertTrue(result["ok"])
        self.assertIsNone(result["staged"])
        self.assertFalse(result["update_available"])
        self.assertFalse(any(kind != "json" for kind, _ in service.calls))

    def test_stage_only_reuses_verified_cache_and_rechecks_digest(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        first = self.run_update(service, stage_only=True, installed=None)
        second = self.run_update(service, stage_only=True, installed=None)
        self.assertEqual(first["staged"], second["staged"])
        self.assertEqual(first["sha256"], second["sha256"])
        Path(second["staged"]).write_bytes(b"tampered")
        third = self.run_update(service, stage_only=True, installed=None)
        self.assertEqual(Path(third["staged"]).read_bytes(), wheel)

    def test_stage_rejects_symlinked_cache_directory(self):
        target = self.tmp / "target"
        target.mkdir()
        link = self.tmp / "link"
        link.symlink_to(target)
        service = fake_release("0.14.10")
        with service.patch(), \
             patch.object(updater, "_source_version", return_value="0.14.9"), \
             patch.object(updater, "_installed_version", return_value=None):
            with self.assertRaises(updater.UpdateError) as caught:
                updater.run_update(stage_only=True, cache_dir=link)
        self.assertIn("cache", str(caught.exception).lower())


# ---------------------------------------------------------------------------
# Apply preconditions
# ---------------------------------------------------------------------------

class PreflightTests(UpdaterTestCase):
    def setUp(self):
        super().setUp()
        mismatch = patch.object(updater, "_virtual_env_mismatch", return_value=None)
        mismatch.start()
        self.addCleanup(mismatch.stop)

    def test_apply_requires_an_active_virtual_environment(self):
        with patch.object(updater, "_in_virtualenv", return_value=False):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._apply_preflight()
        self.assertIn("virtual environment", str(caught.exception).lower())
        self.assertIn("--stage-only", str(caught.exception))

    def test_apply_requires_an_installed_wheel(self):
        with patch.object(updater, "_in_virtualenv", return_value=True), \
             patch.object(updater, "_installed_distribution", return_value=None):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._apply_preflight()
        self.assertIn("wheel", str(caught.exception).lower())

    def test_apply_refuses_editable_and_source_installs(self):
        site = self.tmp / "site-packages"
        site.mkdir()
        dist = FakeDist("0.14.9", editable=True, locate_root=site)
        with patch.object(updater, "_in_virtualenv", return_value=True), \
             patch.object(updater, "_installed_distribution", return_value=dist), \
             patch.object(updater, "_site_packages", return_value=site), \
             patch.object(updater, "_stdlib_dir", return_value=self.tmp):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._apply_preflight()
        self.assertIn("editable", str(caught.exception).lower())

        source = FakeDist("0.14.9", direct_url={"url": "file:///repo", "dir_info": {}},
                          locate_root=site)
        with patch.object(updater, "_in_virtualenv", return_value=True), \
             patch.object(updater, "_installed_distribution", return_value=source), \
             patch.object(updater, "_site_packages", return_value=site), \
             patch.object(updater, "_stdlib_dir", return_value=self.tmp):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._apply_preflight()
        self.assertIn("source", str(caught.exception).lower())

    def test_apply_refuses_system_managed_installs(self):
        site = self.tmp / "site-packages"
        site.mkdir()
        managed = FakeDist("0.14.9", installer="debian", locate_root=site)
        with patch.object(updater, "_in_virtualenv", return_value=True), \
             patch.object(updater, "_installed_distribution", return_value=managed), \
             patch.object(updater, "_site_packages", return_value=site), \
             patch.object(updater, "_stdlib_dir", return_value=self.tmp):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._apply_preflight()
        self.assertIn("debian", str(caught.exception).lower())

    def test_apply_refuses_externally_managed_environment(self):
        site = self.tmp / "site-packages"
        site.mkdir()
        prefix = self.tmp / "venv"
        stdlib = prefix / "lib"
        stdlib.mkdir(parents=True)
        (prefix / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (stdlib / "EXTERNALLY-MANAGED").write_text("managed by the system\n")
        dist = FakeDist("0.14.9", locate_root=site)
        with patch.object(updater, "_in_virtualenv", return_value=True), \
             patch.object(updater, "_installed_distribution", return_value=dist), \
             patch.object(updater, "_site_packages", return_value=site), \
             patch.object(updater, "_stdlib_dir", return_value=stdlib), \
             patch.object(updater, "_venv_prefix", return_value=prefix):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._apply_preflight()
        self.assertIn("externally", str(caught.exception).lower())

    def test_apply_rejects_downgrades_before_staging(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        with self.assertRaises(updater.UpdateError) as caught:
            self.run_update(service, installed="0.14.11")
        self.assertIn("downgrade", str(caught.exception).lower())
        self.assertFalse(any(kind == "download" for kind, _ in service.calls))


# ---------------------------------------------------------------------------
# Apply and rollback
# ---------------------------------------------------------------------------

class ApplyTests(UpdaterTestCase):
    def _apply(self, service, *, dist=None, install_error=None, verify_error=None,
               previous_available=True, installed="0.14.9"):
        previous_wheel = self.wheel_payload(installed)
        if previous_available:
            service.add_release(installed, previous_wheel)
        dist = dist or FakeDist(
            installed, locate_root=self.tmp / "site-packages",
            archive_sha256=hashlib.sha256(previous_wheel).hexdigest())
        self.calls = []

        def install(interpreter, path, sha256, *, force=False):
            self.calls.append(("install", Path(path).name, force))
            if install_error and not force:
                raise updater.UpdateError(install_error)

        def verify(interpreter, version, scratch):
            self.calls.append(("verify", version))
            if verify_error and version == "0.14.10":
                raise updater.UpdateError(verify_error)

        with patch.object(updater, "_apply_preflight", return_value=(dist, installed)), \
             patch.object(updater, "_install_wheel", side_effect=install), \
             patch.object(updater, "_verify_installation", side_effect=verify), \
             patch.object(updater, "_run_pip_check"), \
             patch.object(updater, "_target_python", return_value=sys.executable):
            return self.run_update(service, installed=installed, dist=dist)

    def test_apply_stages_previous_public_wheel_and_installs_new_one(self):
        service = fake_release("0.14.10", wheel=self.wheel_payload())
        result = self._apply(service)
        self.assertTrue(result["ok"])
        self.assertTrue(result["updated"])
        self.assertEqual(result["previous"], "0.14.9")
        self.assertEqual(result["installed"], "0.14.10")
        rollback = Path(result["rollback_wheel"])
        self.assertTrue(rollback.is_file())
        self.assertIn("rollback", rollback.parts)
        if os.name == "posix":
            self.assertEqual(rollback.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(rollback.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.calls, [
            ("install", "palimpsest_memory-0.14.10-py3-none-any.whl", False),
            ("verify", "0.14.10")])
        tags = {url for kind, url in service.calls if kind == "json"}
        self.assertIn(f"{API}/releases/tags/v0.14.9", tags)

    def test_apply_takes_the_environment_lock_even_with_a_custom_cache(self):
        service = fake_release("0.14.10", wheel=self.wheel_payload())
        lock = self.tmp / "runtime" / "environment.lock"
        with patch.object(updater, "_environment_lock_path", return_value=lock) as path:
            result = self._apply(service)
        self.assertTrue(result["updated"])
        path.assert_called_once_with()
        self.assertTrue(lock.exists())

    def test_apply_reports_already_current_without_installing(self):
        service = fake_release("0.14.9", wheel=self.wheel_payload("0.14.9"))
        with patch.object(updater, "_apply_preflight") as preflight, \
             patch.object(updater, "_install_wheel") as install:
            result = self.run_update(service, installed="0.14.9")
        preflight.assert_not_called()
        install.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertFalse(result["updated"])

    def test_apply_fails_closed_when_no_previous_public_wheel_exists(self):
        service = fake_release("0.14.10", wheel=self.wheel_payload())
        with patch.object(updater, "_apply_preflight",
                          return_value=(FakeDist("0.14.9", archive_sha256="a" * 64),
                                        "0.14.9")), \
             patch.object(updater, "_install_wheel") as install:
            with self.assertRaises(updater.UpdateError) as caught:
                self.run_update(service, installed="0.14.9")
        install.assert_not_called()
        self.assertIn("rollback", str(caught.exception).lower())

    def test_apply_fails_closed_when_dependencies_changed(self):
        wheel = self.wheel_payload(requires=(DEPENDENCY, "mcp>=1.12,<2"))
        service = fake_release("0.14.10", wheel=wheel)
        dist = FakeDist("0.14.9", locate_root=self.tmp / "site-packages",
                        archive_sha256="a" * 64)
        with patch.object(updater, "_apply_preflight", return_value=(dist, "0.14.9")), \
             patch.object(updater, "_install_wheel") as install:
            with self.assertRaises(updater.UpdateError) as caught:
                self.run_update(service, installed="0.14.9", dist=dist)
        install.assert_not_called()
        self.assertIn("dependenc", str(caught.exception).lower())

    def test_apply_rolls_back_when_install_fails(self):
        service = fake_release("0.14.10", wheel=self.wheel_payload())
        with self.assertRaises(updater.UpdateError) as caught:
            self._apply(service, install_error="simulated install failure")
        self.assertIn("restored", str(caught.exception).lower())
        self.assertEqual(self.calls, [
            ("install", "palimpsest_memory-0.14.10-py3-none-any.whl", False),
            ("install", "palimpsest_memory-0.14.9-py3-none-any.whl", True),
            ("verify", "0.14.9")])

    def test_apply_rolls_back_when_verification_fails(self):
        service = fake_release("0.14.10", wheel=self.wheel_payload())
        with self.assertRaises(updater.UpdateError) as caught:
            self._apply(service, verify_error="simulated verification failure")
        self.assertIn("restored", str(caught.exception).lower())
        self.assertIn(("install", "palimpsest_memory-0.14.9-py3-none-any.whl", True),
                      self.calls)

    def test_apply_reports_when_rollback_also_fails(self):
        service = fake_release("0.14.10", wheel=self.wheel_payload())
        previous_wheel = self.wheel_payload("0.14.9")
        service.add_release("0.14.9", previous_wheel)
        dist = FakeDist("0.14.9", locate_root=self.tmp / "site-packages",
                        archive_sha256=hashlib.sha256(previous_wheel).hexdigest())
        with patch.object(updater, "_apply_preflight",
                          return_value=(dist, "0.14.9")), \
             patch.object(updater, "_install_wheel",
                          side_effect=updater.UpdateError("simulated install failure")), \
             patch.object(updater, "_restore_previous",
                          return_value=(False, "previous wheel could not be installed")), \
             patch.object(updater, "_run_pip_check"):
            with self.assertRaises(updater.UpdateError) as caught:
                self.run_update(service, installed="0.14.9")
        lower = str(caught.exception).lower()
        self.assertIn("rollback", lower)
        self.assertIn("failed", lower)
        self.assertNotIn("no runtime change", lower)


# ---------------------------------------------------------------------------
# Transport hardening
# ---------------------------------------------------------------------------

class TransportTests(UpdaterTestCase):
    def test_redirects_are_restricted_to_anonymous_https_release_hosts(self):
        handler = updater._SafeRedirects(allowed={"github.com", "release-assets.githubusercontent.com"})
        good = handler.redirect_request(None, None, 302, "Found", {},
                                         "https://release-assets.githubusercontent.com/a")
        self.assertIsNotNone(good)
        for url in ("http://github.com/a", "https://evil.example/a",
                    "https://github.com:444/a", "https://user:pass@github.com/a",
                    "file:///etc/passwd"):
            with self.subTest(url=url):
                with self.assertRaises(updater.UpdateError):
                    handler.redirect_request(None, None, 302, "Found", {}, url)

    def test_requests_carry_no_ambient_credentials(self):
        request = updater._build_request("https://api.github.com/repos/starhound/palimpsest-memory")
        headers = {key.lower() for key, _ in request.header_items()}
        self.assertFalse(headers & {"authorization", "cookie", "proxy-authorization", "private-token"})
        self.assertNotIn("token", request.full_url.lower())

    def test_download_rejects_oversized_streams(self):
        class Response(io.BytesIO):
            status = 200
            def geturl(self):
                return "https://github.com/a"

        with patch.object(updater, "_open_url", return_value=Response(b"x" * 20)):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._http_download("https://github.com/a", self.tmp / "out",
                                       limit=10, expected_size=20,
                                       deadline=time.monotonic() + 5)
        self.assertIn("limit", str(caught.exception).lower())
        self.assertFalse((self.tmp / "out").exists())

    def test_download_enforces_expected_size_and_deadline(self):
        class Response(io.BytesIO):
            status = 200
            def geturl(self):
                return "https://github.com/a"

        with patch.object(updater, "_open_url", return_value=Response(b"x" * 10)):
            with self.assertRaises(updater.UpdateError):
                updater._http_download("https://github.com/a", self.tmp / "out",
                                       limit=100, expected_size=9,
                                       deadline=time.monotonic() + 5)
        with patch.object(updater, "_open_url", return_value=Response(b"x" * 10)):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._http_download("https://github.com/a", self.tmp / "out2",
                                       limit=100, expected_size=10,
                                       deadline=time.monotonic() - 1)
        self.assertIn("timed out", str(caught.exception).lower())

    def test_api_rejects_redirects_and_oversized_json(self):
        class Response(io.BytesIO):
            status = 200
            def __init__(self, body, url):
                super().__init__(body)
                self._url = url
            def geturl(self):
                return self._url

        with patch.object(updater, "_open_url", return_value=Response(b"{}", "https://evil.example/")):
            with self.assertRaises(updater.UpdateError):
                updater._http_json("https://api.github.com/x")
        with patch.object(updater, "_open_url", return_value=Response(b"x" * (updater.MAX_API_BYTES + 1),
                                                                      "https://api.github.com/x")):
            with self.assertRaises(updater.UpdateError):
                updater._http_json("https://api.github.com/x")

    def test_api_rejects_non_200_status(self):
        class Response(io.BytesIO):
            status = 403
            def geturl(self):
                return "https://api.github.com/x"

        with patch.object(updater, "_open_url", return_value=Response(b"{}")):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._http_json("https://api.github.com/x")
        self.assertIn("rate limit", str(caught.exception).lower())

    def test_exclusive_cache_lock_refuses_concurrent_runs(self):
        lock_path = self.tmp / "update.lock"
        with updater._exclusive_lock(lock_path):
            with self.assertRaises(updater.UpdateError) as caught:
                with updater._exclusive_lock(lock_path):
                    pass
        self.assertIn("another", str(caught.exception).lower())


# ---------------------------------------------------------------------------
# Hardening: install origin, venv identity, locks, canonical cache
# ---------------------------------------------------------------------------

class HardeningTests(UpdaterTestCase):
    def _venv(self, name="venv"):
        prefix = self.tmp / name
        prefix.mkdir()
        (prefix / "pyvenv.cfg").write_text("home = /usr/bin\n")
        return prefix

    def _site(self):
        site = self.tmp / "site-packages"
        site.mkdir(exist_ok=True)
        return site

    def _preflight(self, dist, *, prefix=None, stdlib=None, env=None, site=None):
        prefix = prefix or self._venv()
        site = site or self._site()
        stdlib = stdlib or (prefix / "lib")
        stdlib.mkdir(exist_ok=True)
        environment = dict(os.environ)
        environment.pop("VIRTUAL_ENV", None)
        if env:
            environment.update(env)
        with patch.dict(os.environ, environment, clear=True), \
             patch.object(updater, "_in_virtualenv", return_value=True), \
             patch.object(updater, "_installed_distribution", return_value=dist), \
             patch.object(updater, "_site_packages", return_value=site), \
             patch.object(updater, "_stdlib_dir", return_value=stdlib), \
             patch.object(updater, "_venv_prefix", return_value=prefix), \
             patch.object(updater, "_pip_available", return_value=True):
            return updater._apply_preflight()

    def test_installed_archive_digest_is_parsed_from_direct_url(self):
        digest = "a" * 64
        self.assertEqual(updater._installed_archive_sha256(FakeDist(archive_sha256=digest)),
                         digest)
        hashes = FakeDist(direct_url={
            "url": "file:///tmp/w.whl", "archive_info": {"hashes": {"sha256": digest}}})
        self.assertEqual(updater._installed_archive_sha256(hashes), digest)
        for bad in ("missing",
                    {"url": "file:///tmp/w.whl", "archive_info": {}},
                    {"url": "file:///tmp/w.whl", "archive_info": {"hash": "md5:abc"}},
                    {"url": "file:///tmp/w.whl", "archive_info": {"hash": "sha256:xyz"}},
                    {"url": "file:///tmp/w.whl", "dir_info": {}}):
            with self.subTest(bad=bad):
                self.assertIsNone(updater._installed_archive_sha256(FakeDist(direct_url=bad)))

    def test_apply_preflight_requires_a_verifiable_archive_origin(self):
        dist = FakeDist("0.14.9", locate_root=self._site())
        with self.assertRaises(updater.UpdateError) as caught:
            self._preflight(dist)
        lower = str(caught.exception).lower()
        self.assertTrue("origin" in lower or "archive" in lower or "published" in lower)

    def test_apply_preflight_accepts_a_matching_archive_origin(self):
        dist = FakeDist("0.14.9", locate_root=self._site(), archive_sha256="a" * 64)
        distribution, version = self._preflight(dist)
        self.assertIs(distribution, dist)
        self.assertEqual(version, "0.14.9")

    def test_custom_same_version_installation_is_not_replaced(self):
        wheel = self.wheel_payload()
        previous_wheel = self.wheel_payload("0.14.9")
        service = fake_release("0.14.10", wheel=wheel)
        service.add_release("0.14.9", previous_wheel)
        dist = FakeDist("0.14.9", locate_root=self._site(),
                        archive_sha256="c" * 64)
        with patch.object(updater, "_apply_preflight", return_value=(dist, "0.14.9")), \
             patch.object(updater, "_install_wheel") as install, \
             patch.object(updater, "_run_pip_check"):
            with self.assertRaises(updater.UpdateError) as caught:
                self.run_update(service, installed="0.14.9", dist=dist)
        install.assert_not_called()
        lower = str(caught.exception).lower()
        self.assertTrue("custom" in lower or "does not match" in lower or "published" in lower)

    def test_matching_archive_origin_is_passed_to_the_hash_checked_install(self):
        wheel = self.wheel_payload()
        previous_wheel = self.wheel_payload("0.14.9")
        service = fake_release("0.14.10", wheel=wheel)
        service.add_release("0.14.9", previous_wheel)
        dist = FakeDist("0.14.9", locate_root=self._site(),
                        archive_sha256=hashlib.sha256(previous_wheel).hexdigest())
        seen = []

        def install(interpreter, path, sha256, *, force=False):
            seen.append((Path(path).name, sha256, force))

        with patch.object(updater, "_apply_preflight", return_value=(dist, "0.14.9")), \
             patch.object(updater, "_install_wheel", side_effect=install), \
             patch.object(updater, "_verify_installation"), \
             patch.object(updater, "_run_pip_check"), \
             patch.object(updater, "_target_python", return_value=sys.executable):
            result = self.run_update(service, installed="0.14.9", dist=dist)
        self.assertTrue(result["updated"])
        self.assertEqual(seen, [(
            "palimpsest_memory-0.14.10-py3-none-any.whl",
            hashlib.sha256(wheel).hexdigest(), False)])

    def test_venv_prefix_must_contain_pyvenv_cfg(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertIsNotNone(updater._venv_problem(plain))
        self.assertIsNotNone(updater._venv_problem(self.tmp / "missing"))
        marker = self.tmp / "marker"
        marker.write_text("not a directory")
        self.assertIsNotNone(updater._venv_problem(marker))
        no_home = self.tmp / "no-home"
        no_home.mkdir()
        (no_home / "pyvenv.cfg").write_text("version = 3.14.9\n")
        self.assertIsNotNone(updater._venv_problem(no_home))
        self.assertIsNone(updater._venv_problem(self._venv()))

    def test_virtual_env_must_match_the_active_prefix(self):
        prefix = updater._venv_prefix()
        environment = dict(os.environ)
        environment.pop("VIRTUAL_ENV", None)
        with patch.dict(os.environ, environment, clear=True):
            self.assertIsNone(updater._virtual_env_mismatch())
        environment["VIRTUAL_ENV"] = str(prefix)
        with patch.dict(os.environ, environment, clear=True):
            self.assertIsNone(updater._virtual_env_mismatch())
        environment["VIRTUAL_ENV"] = str(self.tmp / "other-venv")
        with patch.dict(os.environ, environment, clear=True):
            self.assertIsNotNone(updater._virtual_env_mismatch())

    def test_apply_preflight_rejects_a_mismatched_virtual_env(self):
        dist = FakeDist("0.14.9", locate_root=self._site(), archive_sha256="a" * 64)
        with self.assertRaises(updater.UpdateError) as caught:
            self._preflight(dist, env={"VIRTUAL_ENV": str(self.tmp / "other-venv")})
        self.assertIn("virtual_env", str(caught.exception).lower())

    def test_externally_managed_base_marker_does_not_block_a_virtualenv(self):
        site = self._site()
        prefix = self._venv()
        stdlib = self.tmp / "base-stdlib"
        stdlib.mkdir()
        (stdlib / "EXTERNALLY-MANAGED").write_text("managed by the system\n")
        dist = FakeDist("0.14.9", locate_root=site, archive_sha256="a" * 64)
        problem = updater._install_kind_problem(dist, site, stdlib, prefix)
        self.assertIsNone(problem)

    def test_externally_managed_marker_inside_the_prefix_blocks(self):
        site = self._site()
        prefix = self._venv()
        (prefix / "EXTERNALLY-MANAGED").write_text("managed\n")
        dist = FakeDist("0.14.9", locate_root=site, archive_sha256="a" * 64)
        problem = updater._install_kind_problem(dist, site, prefix / "lib", prefix)
        self.assertIn("externally", (problem or "").lower())

    def test_environment_lock_is_independent_of_the_cache_directory(self):
        first = updater._environment_lock_path()
        second = updater._environment_lock_path()
        self.assertEqual(first, second)
        self.assertNotIn(self.cache, first.parents)
        with updater._exclusive_lock(first):
            with self.assertRaises(updater.UpdateError) as caught:
                with updater._exclusive_lock(second):
                    pass
        self.assertIn("another", str(caught.exception).lower())

    def test_lock_rejects_symlink_targets(self):
        target = self.tmp / "real.lock"
        target.write_text("")
        link = self.tmp / "link.lock"
        link.symlink_to(target)
        with self.assertRaises(updater.UpdateError) as caught:
            with updater._exclusive_lock(link):
                pass
        self.assertIn("lock", str(caught.exception).lower())

    def test_lock_directory_rejects_symlinks_and_world_writable_paths(self):
        real = self.tmp / "real-dir"
        real.mkdir()
        link = self.tmp / "dir-link"
        link.symlink_to(real)
        with self.assertRaises(updater.UpdateError):
            updater._check_lock_directory(link)
        if os.name == "posix":
            open_dir = self.tmp / "open-dir"
            open_dir.mkdir()
            os.chmod(open_dir, 0o777)
            with self.assertRaises(updater.UpdateError) as caught:
                updater._check_lock_directory(open_dir)
            self.assertIn("world-writable", str(caught.exception).lower())

    def test_lock_identity_requires_owner_private_regular_file(self):
        path = self.tmp / "ok.lock"
        path.write_text("")
        os.chmod(path, 0o600)
        stat = os.stat(path)
        self.assertIsNone(updater._lock_identity_problem(stat))
        def fake(mode, uid, nlink):
            return types.SimpleNamespace(st_mode=mode, st_uid=uid, st_nlink=nlink)
        for broken, expected in (
                (fake(stat.st_mode, stat.st_uid + 1, stat.st_nlink), "owned by another"),
                (fake(stat.st_mode, stat.st_uid, 2), "link"),
                (fake(0o100666, stat.st_uid, 1), "permission"),
                (fake(0o040700, stat.st_uid, 1), "regular")):
            with self.subTest(expected=expected):
                problem = updater._lock_identity_problem(broken)
                self.assertIsNotNone(problem)
                self.assertIn(expected, problem.lower())

    def test_cache_reuse_requires_the_canonical_manifest_digest_and_length(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        self.run_update(service, stage_only=True, installed=None)
        manifest = self.cache / "v0.14.10" / "SHA256SUMS"
        canonical = manifest.read_bytes()
        digest = hashlib.sha256(canonical).hexdigest()
        for tampered in (canonical.replace(b"a" * 64, b"c" * 64, 1),
                         canonical + f"{'d' * 64}  extra.txt\n".encode(),
                         canonical + b"# length changed\n"):
            with self.subTest(tampered=tampered[:80]):
                manifest.write_bytes(tampered)
                self.run_update(service, stage_only=True, installed=None)
                self.assertEqual(manifest.read_bytes(), canonical)
                self.assertEqual(hashlib.sha256(manifest.read_bytes()).hexdigest(), digest)

    def test_cached_wheel_size_must_match_the_asset_size(self):
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        result = self.run_update(service, stage_only=True, installed=None)
        target = Path(result["staged"]).parent
        digest = hashlib.sha256(wheel).hexdigest()
        manifest = (target / "SHA256SUMS").read_bytes()
        verified = updater._verify_staged_files(
            target, Path(result["staged"]).name, "0.14.10",
            digest, len(wheel) + 1, hashlib.sha256(manifest).hexdigest(), len(manifest))
        self.assertIsNone(verified)

    def test_install_wheel_uses_an_isolated_hash_checked_requirement_file(self):
        wheel = build_wheel(self.tmp / "install.whl", "0.14.10")
        digest = updater._sha256_file(wheel)
        captured = {}

        def run(command, *, timeout):
            requirement = Path(command[command.index("-r") + 1])
            captured["command"] = list(command)
            captured["path"] = requirement
            captured["text"] = requirement.read_text()
            captured["mode"] = requirement.stat().st_mode & 0o777
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(updater, "_run", side_effect=run):
            updater._install_wheel(sys.executable, wheel, digest)
        command = captured["command"]
        for flag in ("-I", "--isolated", "install", "--no-deps", "--no-index",
                     "--no-cache-dir", "--require-hashes"):
            self.assertIn(flag, command)
        self.assertEqual(captured["mode"], 0o600)
        self.assertIn(f"--hash=sha256:{digest}", captured["text"])
        self.assertIn(wheel.resolve().as_uri(), captured["text"])
        self.assertEqual(captured["text"].count("\n"), 1)
        self.assertFalse(captured["path"].exists())

    def test_install_wheel_refuses_digest_drift_before_running_pip(self):
        wheel = build_wheel(self.tmp / "install2.whl", "0.14.10")
        with patch.object(updater, "_run") as run:
            with self.assertRaises(updater.UpdateError):
                updater._install_wheel(sys.executable, wheel, "0" * 64)
        run.assert_not_called()

    def test_rollback_install_is_forced_and_hash_checked(self):
        wheel = build_wheel(self.tmp / "rollback.whl", "0.14.9")
        digest = updater._sha256_file(wheel)
        captured = {}

        def run(command, *, timeout):
            captured["command"] = list(command)
            captured["text"] = Path(command[command.index("-r") + 1]).read_text()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(updater, "_run", side_effect=run):
            updater._install_wheel(sys.executable, wheel, digest, force=True)
        self.assertIn("--force-reinstall", captured["command"])
        self.assertIn(f"--hash=sha256:{digest}", captured["text"])

    def test_pip_failure_output_is_not_echoed(self):
        wheel = build_wheel(self.tmp / "private.whl", "0.14.10")
        digest = updater._sha256_file(wheel)
        failure = subprocess.CompletedProcess(
            ["pip"], 1, "https://secret.invalid/path?token=abc", "Traceback: secret")
        with patch.object(updater, "_run", return_value=failure):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._install_wheel(sys.executable, wheel, digest)
        message = str(caught.exception)
        self.assertNotIn("secret", message)
        self.assertNotIn("https://", message)

    def test_stage_only_never_takes_the_runtime_lock_or_writes_outside_the_cache(self):
        sandbox = self.tmp / "sandbox"
        sandbox.mkdir()
        cache = sandbox / "cache"
        wheel = self.wheel_payload()
        service = fake_release("0.14.10", wheel=wheel)
        guard = patch.object(updater, "_environment_lock_path",
                             side_effect=AssertionError("stage-only took the runtime lock"))
        with guard, service.patch(), \
             patch.object(updater, "_installed_version", return_value=None), \
             patch.object(updater, "_source_version", return_value=None):
            result = updater.run_update(stage_only=True, cache_dir=cache)
        self.assertTrue(result["ok"])
        created = {path for path in sandbox.rglob("*")}
        self.assertTrue(created)
        for path in created:
            self.assertTrue(path == cache or cache in path.parents, path)

    def test_unexpected_failures_do_not_claim_the_runtime_was_untouched(self):
        with patch.object(updater, "_run_update", side_effect=OSError("simulated")):
            with self.assertRaises(updater.UpdateError) as caught:
                updater.run_update()
        lower = str(caught.exception).lower()
        self.assertNotIn("no runtime change", lower)
        self.assertNotIn("no changes were made", lower)
        self.assertIn("verify", lower)

    def test_crash_recovery_limitation_is_documented(self):
        self.assertIn("crash", (updater.__doc__ or "").lower())


# ---------------------------------------------------------------------------
# Isolated local install (real pip, local wheels, no network)
# ---------------------------------------------------------------------------

@unittest.skipUnless(os.name == "posix", "virtual environment test requires POSIX")
class IsolatedInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="palimpsest-updater-venv-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.old_wheel = build_wheel(cls.tmp / "palimpsest_memory-0.14.9-py3-none-any.whl",
                                    "0.14.9")
        cls.new_wheel = build_wheel(cls.tmp / "palimpsest_memory-0.14.10-py3-none-any.whl",
                                    "0.14.10")
        cls.venv_dir = cls.tmp / "venv"
        try:
            venv.EnvBuilder(with_pip=True, clear=True).create(cls.venv_dir)
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
            raise unittest.SkipTest(f"cannot create a virtual environment: {exc}")
        cls.python = cls.venv_dir / "bin" / "python"
        # PR CI installs project metadata in the checkout and exports PYTHONPATH.
        # Seed and inspect only the fixture venv, never the publishing checkout.
        install = subprocess.run(
            [str(cls.python), "-I", "-m", "pip", "--isolated", "install", "--force-reinstall",
             "--no-index", "--no-deps", "--disable-pip-version-check", str(cls.old_wheel)],
            capture_output=True, text=True, timeout=180, cwd=cls.tmp, env=updater._subprocess_env())
        if install.returncode != 0:
            raise AssertionError(f"cannot install the fixture wheel: {install.stderr[-300:]}")
        cls.checkout = cls.tmp / "publishing-checkout"
        metadata = cls.checkout / "palimpsest_memory-0.14.10.dist-info"
        metadata.mkdir(parents=True)
        (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: palimpsest-memory\nVersion: 0.14.10\n")

    def setUp(self):
        # Run the production updater with newer checkout metadata in its working directory.
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.checkout)

    def installed_version(self):
        result = subprocess.run(
            [str(self.python), "-I", "-c", "import importlib.metadata as m, palimpsest, sys; "
             "from pathlib import Path; d = m.distribution('palimpsest-memory'); "
             "origin = Path(palimpsest.__file__).resolve(); "
             "assert origin.is_relative_to(Path(sys.prefix).resolve()); "
             "assert Path(d.locate_file('palimpsest/__init__.py')).resolve() == origin; print(d.version)"],
            capture_output=True, text=True, timeout=60, cwd=self.tmp,
            env=updater._subprocess_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_real_install_verify_and_rollback(self):
        self.assertEqual(self.installed_version(), "0.14.9")
        scratch = self.tmp / "cache"
        updater._apply_staged(str(self.python), new_wheel=self.new_wheel,
                              new_sha256=updater._sha256_file(self.new_wheel),
                              previous_wheel=self.old_wheel,
                              previous_sha256=updater._sha256_file(self.old_wheel),
                              target_version="0.14.10",
                              previous_version="0.14.9", scratch_dir=scratch)
        self.assertEqual(self.installed_version(), "0.14.10")
        restored, problem = updater._restore_previous(str(self.python), self.old_wheel,
                                                      updater._sha256_file(self.old_wheel),
                                                      "0.14.9", scratch)
        self.assertTrue(restored, problem)
        self.assertEqual(self.installed_version(), "0.14.9")

    def test_real_verification_failure_restores_the_previous_wheel(self):
        self.assertEqual(self.installed_version(), "0.14.9")
        scratch = self.tmp / "cache-failure"
        with self.assertRaises(updater.UpdateError) as caught:
            updater._apply_staged(str(self.python), new_wheel=self.new_wheel,
                                  new_sha256=updater._sha256_file(self.new_wheel),
                                  previous_wheel=self.old_wheel,
                                  previous_sha256=updater._sha256_file(self.old_wheel),
                                  target_version="9.9.9",
                                  previous_version="0.14.9", scratch_dir=scratch)
        self.assertIn("restored", str(caught.exception).lower())
        self.assertEqual(self.installed_version(), "0.14.9")


if __name__ == "__main__":
    unittest.main()