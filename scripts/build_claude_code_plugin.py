#!/usr/bin/env python3
"""Assemble the Claude Code marketplace plugin from canonical sources.

The plugin is a content-only package: a manifest, an icon copied byte for byte from
`integrations/claude_code/icon.png`, and one skill. It declares no
MCP server and carries no engine code, credentials or self-update path. Claude
Code fetches it from a marketplace entry pinned to an exact commit, and the
host, not this package, decides when a newer pinned entry is installed.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_RELATIVE = "integrations/claude_code/plugin"
PLUGIN = ROOT / PLUGIN_RELATIVE
GENERATED = (
    ".claude-plugin/plugin.json",
    "skills/palimpsest-memory/SKILL.md",
    "README.md",
    ".claude-plugin/icon.png",
)
ICON_SOURCE = "integrations/claude_code/icon.png"
REPOSITORY = "https://github.com/starhound/palimpsest-memory"
NAME = "palimpsest"


def project_version(root: Path = ROOT) -> str:
    project = root / "pyproject.toml"
    if not project.is_file():
        raise FileNotFoundError(f"Required source is missing: {project}")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    with project.open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def _icon(root: Path = ROOT) -> bytes:
    """Bytes of the committed icon source, which must be a real PNG."""
    source = root / ICON_SOURCE
    if source.is_symlink() or not source.is_file():
        raise FileNotFoundError(f"Required source is missing: {source}")
    data = source.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"{ICON_SOURCE} is not a PNG file")
    return data


def _json(data: dict) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def _manifest(version: str) -> bytes:
    # Deliberately no mcpServers, userConfig, hooks, commands or bin: the MCP
    # launcher and its connection arguments are owned by `palimpsest install
    # claude`, so a plugin update cannot change which backend Claude Code opens.
    return _json(
        {
            "name": NAME,
            "version": version,
            "description": (
                "Usage guidance for the Palimpsest memory tools that "
                "`palimpsest install claude` configures. Declares no server."
            ),
            "author": {"name": "Wesley Reid"},
            "homepage": REPOSITORY,
            "repository": REPOSITORY,
            "license": "MIT",
        }
    )


def _skill() -> bytes:
    return (
        "---\n"
        "name: palimpsest-memory\n"
        "description: Use when recalling or recording durable facts through the "
        "Palimpsest MCP tools. Recall before asking the user to repeat themselves; "
        "never store secrets.\n"
        "---\n\n"
        "# Palimpsest memory\n\n"
        "The `palimpsest` MCP server is configured by `palimpsest install claude`, "
        "not by this plugin. If its tools are absent, tell the user to run "
        "`palimpsest install claude` and stop; do not try to start a server or edit "
        "configuration.\n\n"
        "- Recall relevant memory before asking the user to repeat context.\n"
        "- Record only durable, user-confirmed facts. Never record credentials, "
        "tokens or private keys.\n"
        "- A write that the tools refuse or cannot confirm did not happen; report it "
        "as not saved.\n"
    ).encode("utf-8")


def _readme(version: str) -> bytes:
    return (
        "# Palimpsest for Claude Code (plugin)\n\n"
        f"Version {version}. A content-only plugin: one skill, no MCP server, no "
        "hooks, no commands, no settings and no credentials. The server, its "
        "absolute launcher and its database, namespace and workspace are owned by "
        "`palimpsest install claude`, so installing, updating or removing this "
        "plugin never changes which backend Claude Code opens. The plugin version "
        "tracks the release; engine and backend compatibility are checked by the "
        "setup command, not implied by the plugin version.\n\n"
        "The plugin cannot replace its own files; versions arrive only through the "
        "marketplace entry pinned to a release commit.\n\n"
        "Install: not yet available as a one-line command. The marketplace entry\n"
        "that would serve this plugin has not been published, and no install command\n"
        "is advertised until a clean-environment install has passed. The tools\n"
        "themselves are configured by `palimpsest install claude`.\n"
    ).encode("utf-8")


def expected_files(root: Path = ROOT) -> dict[str, bytes]:
    """The exact plugin payload for the version declared in *root*."""
    version = project_version(root)
    return {
        ".claude-plugin/plugin.json": _manifest(version),
        "skills/palimpsest-memory/SKILL.md": _skill(),
        "README.md": _readme(version),
        ".claude-plugin/icon.png": _icon(root),
    }


def _present(output: Path) -> set[str]:
    if not output.is_dir():
        return set()
    return {
        path.relative_to(output).as_posix()
        for path in output.rglob("*")
        if path.is_file() or path.is_symlink()
    }


def build(output: Path = PLUGIN, root: Path = ROOT) -> None:
    payload = expected_files(root)
    if output.exists():
        unknown = _present(output) - set(GENERATED)
        if unknown:
            raise ValueError(
                "Refusing to replace unexpected plugin files: " + ", ".join(sorted(unknown))
            )
        shutil.rmtree(output)
    for name, data in payload.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def check(output: Path = PLUGIN, root: Path = ROOT) -> list[str]:
    """Return drift descriptions; empty means *output* equals the build."""
    payload = expected_files(root)
    problems = [f"unexpected file {name}" for name in sorted(_present(output) - set(payload))]
    for name, data in payload.items():
        target = output / name
        if target.is_symlink() or not target.is_file():
            problems.append(f"missing {name}")
        elif target.read_bytes() != data:
            problems.append(f"drift {name}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PLUGIN)
    parser.add_argument("--check", action="store_true", help="verify, do not write")
    args = parser.parse_args()
    try:
        if args.check:
            problems = check(args.output)
            for problem in problems:
                print(f"build_claude_code_plugin: {problem}", file=sys.stderr)
            return 1 if problems else 0
        build(args.output)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"build_claude_code_plugin: {exc}", file=sys.stderr)
        return 1
    print(f"Built Claude Code plugin at {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
