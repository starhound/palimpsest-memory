"""Install profile of a managed Palimpsest virtual environment.

``full`` (the default) means the ``all`` extra is wanted; ``minimal`` is the
explicit opt-out and is only ever set by the user.  The profile is one small file
inside the venv, so it travels with the environment and survives upgrades.  This
module never installs anything or contacts the network: it only reports which
``all`` dependencies are missing and the exact pip command that would add them.
"""
from __future__ import annotations

import importlib.metadata
import re
import shlex
from pathlib import Path
from typing import Callable, Iterable

PROFILE_FILE = "palimpsest-install-profile"
PROFILES = ("full", "minimal")
# Native dependencies must arrive as prebuilt wheels (kept in step with install.sh).
BINARY_ONLY = ("cryptography,pymongo,numpy,onnxruntime,tokenizers,tree-sitter,tree-sitter-javascript,tree-sitter-typescript,"
               "tree-sitter-go,tree-sitter-rust,tree-sitter-java")
_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_EXTRA = re.compile(r"""extra\s*==\s*['"]([^'"]+)['"]""")


def read_profile(prefix) -> str:
    """Return ``minimal`` only when explicitly recorded; anything else is ``full``."""
    try:
        text = (Path(prefix) / PROFILE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return "full"
    return "minimal" if text == "minimal" else "full"


def write_profile(prefix, profile: str) -> None:
    if profile not in PROFILES:
        raise ValueError(f"unknown install profile {profile!r}; expected one of {PROFILES}")
    (Path(prefix) / PROFILE_FILE).write_text(profile + "\n", encoding="utf-8")


def _installed(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _applies(marker: str) -> bool:
    """False only when the environment marker (ignoring ``extra``) proves the platform unsupported."""
    try:
        try:
            from packaging.markers import Marker
        except ImportError:  # pip vendors it, so every managed venv has it
            from pip._vendor.packaging.markers import Marker
        return bool(Marker(marker.strip()).evaluate({"extra": "all"}))
    except Exception:
        return True  # cannot decide: keep reporting rather than hide a gap


def missing_dependencies(requires: Iterable[str], installed: Callable[[str], str | None] = _installed) -> list[str]:
    """Applicable full-profile requirements missing or outside the supported range."""
    missing = []
    for raw in requires:
        requirement, _, marker = raw.partition(";")
        match = _EXTRA.search(marker)
        name = _NAME.match(requirement)
        if not match or match.group(1) != "all" or not name:
            continue
        if not _applies(marker):
            continue
        version = installed(name.group(1))
        if version is not None:
            try:
                try:
                    from packaging.requirements import Requirement
                except ImportError:
                    from pip._vendor.packaging.requirements import Requirement
                if Requirement(requirement.strip()).specifier.contains(version):
                    continue
            except (ImportError, ValueError):
                pass  # Cannot verify compatibility: report the requirement.
        missing.append(requirement.strip())
    return missing


def upgrade_report(profile: str, requires: Iterable[str], version: str,
                   installed: Callable[[str], str | None] = _installed, *, wheel: Path | None = None) -> dict:
    """Report only; the caller decides whether to run the (network) command."""
    if profile == "minimal":
        return {"install_profile": "minimal", "missing_dependencies": []}
    missing = missing_dependencies(requires, installed)
    report = {"install_profile": "full", "missing_dependencies": missing}
    if missing:
        target = f"{wheel}[all]" if wheel is not None else f"palimpsest-memory[all]=={version}"
        report["dependency_command"] = f"python -m pip install --only-binary={BINARY_ONLY} {shlex.quote(target)}"
    return report
