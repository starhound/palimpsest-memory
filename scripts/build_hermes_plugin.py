#!/usr/bin/env python3
"""Assemble the catalog-loadable Hermes Palimpsest plugin from canonical sources."""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "integrations" / "hermes" / "plugin"
SOURCES = {
    "cli.py": ROOT / "integrations" / "hermes" / "cli.py",
    "__init__.py": ROOT / "integrations" / "hermes" / "authority.py",
    "authority_store.py": ROOT / "integrations" / "hermes" / "authority_store.py",
    "authority_client.py": ROOT / "palimpsest" / "authority_client.py",
    "relationship_policy.py": ROOT / "palimpsest" / "relationship_policy.py",
    "retrieval.py": ROOT / "palimpsest" / "retrieval.py",
    "capture_redaction.py": ROOT / "palimpsest" / "redaction.py",
}
UI_SOURCES = {
    "dashboard/manifest.json": ROOT / "integrations" / "hermes" / "ui" / "dashboard" / "manifest.json",
    "dashboard/plugin_api.py": ROOT / "integrations" / "hermes" / "ui" / "dashboard" / "plugin_api.py",
    "dashboard/dist/library-v4.js": (ROOT / "integrations" / "hermes" / "ui" / "dashboard"
                                     / "dist" / "library-v4.js"),
    "dashboard/dist/library-v3.css": (ROOT / "integrations" / "hermes" / "ui" / "dashboard"
                                      / "dist" / "library-v3.css"),
    "desktop/plugin.js": ROOT / "integrations" / "hermes" / "ui" / "desktop" / "plugin.js",
}
GENERATED = set(SOURCES) | set(UI_SOURCES) | {"plugin.yaml", "README.md"}
ENVIRONMENT = (
    ("PALIMPSEST_AUTHORITY_ENDPOINT", True, False),
    ("PALIMPSEST_AUTHORITY_NAMESPACE", True, False),
    ("PALIMPSEST_AUTHORITY_WORKSPACE", True, False),
    ("PALIMPSEST_READ_TOKEN", True, True),
    ("PALIMPSEST_WRITE_TOKEN", False, True),
)


def _version() -> str:
    project = ROOT / "pyproject.toml"
    if not project.is_file():
        raise FileNotFoundError(f"Required source is missing: {project}")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    with project.open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def _manifest(version: str) -> bytes:
    lines = [
        "name: palimpsest",
        f'version: "{version}"',
        'description: "Palimpsest memory provider for a scoped loopback authority"',
        'requires_hermes: ">=1.0.0"',
        "requires_env:",
    ]
    for name, required, secret in ENVIRONMENT:
        lines.extend((f"  - name: {name}", f"    required: {str(required).lower()}"))
        if secret:
            lines.append("    secret: true")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _readme() -> bytes:
    return (
        "# Palimpsest Hermes memory provider\n\n"
        "Uses a loopback Palimpsest authority as Hermes' memory provider. Configure "
        "`PALIMPSEST_AUTHORITY_ENDPOINT`, `PALIMPSEST_AUTHORITY_NAMESPACE`, "
        "`PALIMPSEST_AUTHORITY_WORKSPACE`, and `PALIMPSEST_READ_TOKEN`; "
        "`PALIMPSEST_WRITE_TOKEN` is optional and enables writes. Tokens are read through "
        "Hermes' secret scope when available.\n"
    ).encode("utf-8")


def _panel_manifest(source: bytes, version: str) -> bytes:
    """Stamp the panel manifest with this build's version."""
    import json

    document = json.loads(source.decode("utf-8"))
    document["version"] = version
    return (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")


def build(output: Path = PLUGIN) -> None:
    missing = [path for path in (*SOURCES.values(), *UI_SOURCES.values(), ROOT / "pyproject.toml")
               if not path.is_file()]
    if missing:
        raise FileNotFoundError("Required plugin source is missing: " + ", ".join(map(str, missing)))
    payload = {name: source.read_bytes() for name, source in SOURCES.items()}
    version = _version()
    payload.update({name: source.read_bytes() for name, source in UI_SOURCES.items()})
    # The panel carries its own manifest; keep its version honest.
    payload["dashboard/manifest.json"] = _panel_manifest(payload["dashboard/manifest.json"], version)
    payload["plugin.yaml"] = _manifest(version)
    payload["README.md"] = _readme()

    if output.exists():
        cache = output / "__pycache__"
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache)
        elif cache.exists() or cache.is_symlink():
            cache.unlink()
        expected_top = {name.split("/")[0] for name in GENERATED}
        unknown = {entry.name for entry in output.iterdir()} - expected_top
        if unknown:
            raise ValueError("Refusing to replace unexpected plugin files: " + ", ".join(sorted(unknown)))
    output.mkdir(parents=True, exist_ok=True)
    for name, data in payload.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for stale in GENERATED - set(payload):
        candidate = output / stale
        if candidate.is_file():
            candidate.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PLUGIN)
    args = parser.parse_args()
    try:
        build(args.output)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"build_hermes_plugin: {exc}", file=sys.stderr)
        return 1
    print(f"Built Hermes plugin at {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
