"""Check that the committed Python 3.14 CI lock covers current manifests."""

from __future__ import annotations

import argparse
import hashlib
import re
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[1]
LOCK = Path("requirements-ci.lock")
LOCK_INPUTS = (
    Path("pyproject.toml"),
    Path("requirements-ci.in"),
    Path("requirements-docs.txt"),
    Path("requirements-hermes-test.txt"),
    Path("requirements-lint.txt"),
)
HEADER = "# palimpsest-input-sha256: "
CI_EXTRAS = ("mcp", "audit", "code", "documents", "ui-sso", "opensearch-json", "semantic")


def _normal_requirement(value: str) -> str:
    return "".join(value.lower().replace("'", '"').split())


def input_fingerprint(root: Path = ROOT) -> str:
    digest = hashlib.sha256()
    for relative in LOCK_INPUTS:
        path = root / relative
        data = path.read_bytes()
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def build_requirements(root: Path = ROOT) -> list[str]:
    """Pinned build-backend requirements installed from the same lock."""
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return list(metadata.get("build-system", {}).get("requires", []))


def declared_requirements(root: Path = ROOT) -> set[str]:
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata["project"]
    # Build requirements are installed from the same lock: CI builds the project
    # with --no-build-isolation, so an unlocked setuptools pin would be an
    # implicit, unpinned build dependency.
    values = build_requirements(root) + list(project.get("dependencies", []))
    optional = project.get("optional-dependencies", {})
    for name in CI_EXTRAS:
        values.extend(optional.get(name, []))
    for relative in LOCK_INPUTS[2:]:
        for line in (root / relative).read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                values.append(stripped)
    return {_normal_requirement(value) for value in values}


def input_requirements(root: Path = ROOT) -> set[str]:
    return {
        _normal_requirement(line.strip())
        for line in (root / "requirements-ci.in").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _canonical_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _requirement_names(values: set[str]) -> set[str]:
    names = set()
    for value in values:
        match = re.match(r"\s*([A-Za-z0-9_.-]+)", value)
        if match is None:
            raise ValueError("CI requirement has an unrecognized package name")
        # The lock targets CPython 3.14 on Linux; tomli is a pre-3.11 fallback.
        if "python_version<\"3.11\"" in value.replace(" ", ""):
            continue
        names.add(_canonical_name(match.group(1)))
    return names


def _locked_packages(content: str) -> tuple[set[str], list[str]]:
    package_names = set()
    errors = []
    current_name = None
    current_hashes = 0
    for line in [*content.splitlines()[1:], "__END__"]:
        match = re.match(r"^([A-Za-z0-9_.-]+)==[^\s\\]+", line)
        if match:
            if current_name is not None and current_hashes == 0:
                errors.append(current_name)
            current_name = match.group(1)
            package_names.add(_canonical_name(current_name))
            current_hashes = 0
        elif current_name is not None and "--hash=sha256:" in line:
            current_hashes += 1
    if current_name is not None and current_hashes == 0:
        errors.append(current_name)
    return package_names, errors


def check_lock(root: Path = ROOT, lock: Path = LOCK) -> None:
    path = root / lock
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError("requirements-ci.lock is missing") from exc
    first = content.splitlines()[0] if content.splitlines() else ""
    expected = HEADER + input_fingerprint(root)
    if first != expected:
        raise ValueError("CI dependency lock is stale; regenerate it from the current manifests")
    missing = declared_requirements(root) - input_requirements(root)
    if missing:
        raise ValueError("requirements-ci.in omits declared requirements: " + ", ".join(sorted(missing)))
    locked, unpinned = _locked_packages(content)
    missing_from_lock = _requirement_names(input_requirements(root)) - locked
    if missing_from_lock:
        raise ValueError("CI lock omits direct requirements: " + ", ".join(sorted(missing_from_lock)))
    if unpinned:
        raise ValueError("CI lock has package entries without hashes: " + ", ".join(unpinned))
    if not locked:
        raise ValueError("CI dependency lock must contain exact versions and SHA-256 hashes")


def refresh_header(root: Path = ROOT, lock: Path = LOCK) -> None:
    path = root / lock
    lines = path.read_text(encoding="utf-8").splitlines()
    lines = [line for line in lines if not line.startswith(HEADER)]
    lines.insert(0, HEADER + input_fingerprint(root))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-header", action="store_true",
                        help="write the current input fingerprint after regenerating the lock")
    args = parser.parse_args(argv)
    if args.refresh_header:
        refresh_header()
    try:
        check_lock()
    except ValueError as exc:
        parser.exit(1, f"dependency lock check failed: {exc}\n")
    print("CI dependency lock matches declared manifests and includes SHA-256 pins")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
