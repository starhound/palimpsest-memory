#!/usr/bin/env python3
"""Assemble the Codex plugin package from canonical sources (prepare only).

The package is content-only: a ``.codex-plugin/plugin.json`` manifest, one skill, one
icon copied byte for byte from ``integrations/claude_code/icon.png`` and a README. It
declares no MCP server, hooks, apps or credentials and carries no engine code. The
Palimpsest tools themselves come from ``palimpsest install codex``, which edits the
user's ``$CODEX_HOME/config.toml``; this package never does.

Manifest fields follow the Codex compatibility format documented at
https://developers.openai.com/plugins/deploy/submission (manifest field reference) and
https://developers.openai.com/plugins/build/plugins (plugin structure, path rules).

This script is not part of the production wheel; it is a development/submission tool.

    build_codex_plugin.py [--output DIR]          write the plugin directory
    build_codex_plugin.py --check [--output DIR]  verify, do not write
    build_codex_plugin.py --zip FILE              write a reproducible ZIP, print SHA-256
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_RELATIVE = "integrations/codex/plugin"
PLUGIN = ROOT / PLUGIN_RELATIVE
ICON_SOURCE = "integrations/claude_code/icon.png"
NAME = "palimpsest"
REPOSITORY = "https://github.com/starhound/palimpsest-memory"
ICON_PATH = "assets/icon.png"
MANIFEST_PATH = ".codex-plugin/plugin.json"
SKILL_PATH = "skills/palimpsest-memory/SKILL.md"
GENERATED = (MANIFEST_PATH, SKILL_PATH, ICON_PATH, "README.md")

# Declared because the skill is useless without a local stdio MCP server that the
# package cannot ship. Docs (deploy/desktop-only): legacy manifests set this at top level.
REQUIRES_LOCAL_EXECUTOR = True

# Limits from the manifest field reference (public submission).
LIMITS = {"name": 64, "displayName": 30, "shortDescription": 30, "longDescription": 4000,
          "developerName": 80, "description": 4000, "keywords": 25, "author.name": 120}
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # earliest representable ZIP timestamp

# Keys that would make the package open a server, run code or carry connection state.
FORBIDDEN_MANIFEST_KEYS = ("mcpServers", "apps", "hooks", "commands", "bin", "userConfig",
                           "mcp", "scripts", "env", "headers", "auth")
CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."),  # JWT
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|passw(?:or)?d|token|client[_-]?secret)\b"
               r"[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"),  # creds in URL
)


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
    source = root / ICON_SOURCE
    if source.is_symlink() or not source.is_file():
        raise FileNotFoundError(f"Required source is missing: {source}")
    data = source.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"{ICON_SOURCE} is not a PNG file")
    return data


def _json(data: dict) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


LONG_DESCRIPTION = (
    "Palimpsest is a local memory store for coding agents. This plugin adds one skill that "
    "tells Codex how to use the Palimpsest tools: recall remembered facts when you ask for "
    "them, and record a fact only when you ask Codex to remember it.\n\n"
    "Requires a local install: this plugin contains no server and no data. Install the "
    "Palimpsest command-line tool, then run `palimpsest install codex` to add the memory "
    "tools to your Codex configuration. Without that step the skill does nothing and "
    "will tell you so.\n\n"
    "No automatic injection: nothing is recalled or saved in the background, and no "
    "memory is added to your prompts unless you ask. Your memory stays in the database "
    "you configured on your own machine; this plugin sends nothing anywhere.\n\n"
    "Limits: the plugin does not replace Codex's built-in memory, does not install or "
    "update the Palimpsest tools, and cannot change which database the tools open. "
    "`palimpsest uninstall codex` removes the tool configuration without deleting "
    "your memory data."
)


def _manifest(version: str) -> bytes:
    # Deliberately no mcpServers, apps, hooks, commands or credentials: the MCP launcher
    # and its arguments are owned by `palimpsest install codex`.
    manifest = {
        "name": NAME,
        "version": version,
        "description": ("Usage guidance for the Palimpsest memory tools that "
                        "`palimpsest install codex` configures. Declares no server."),
        "author": {"name": "Wesley Reid", "url": REPOSITORY},
        "homepage": REPOSITORY,
        "repository": REPOSITORY,
        "license": "MIT",
        "keywords": ["memory", "recall", "local-first", "mcp", "palimpsest"],
        "skills": "./skills/",
        "requires_local_executor": REQUIRES_LOCAL_EXECUTOR,
        "interface": {
            "displayName": "Palimpsest Memory",
            "shortDescription": "On-request local memory",
            "longDescription": LONG_DESCRIPTION,
            "developerName": "Wesley Reid",
            "category": "Productivity",
            "capabilities": ["Recall remembered facts on request",
                             "Record user-confirmed facts on request"],
            "websiteURL": REPOSITORY,
            "supportURL": REPOSITORY + "/issues",
            "defaultPrompt": ["Recall what we decided about this project.",
                              "Remember that I prefer small, focused commits."],
            "composerIcon": "./" + ICON_PATH,
            "logo": "./" + ICON_PATH,
        },
    }
    return _json(manifest)


def _skill() -> bytes:
    return (
        "---\n"
        "name: palimpsest-memory\n"
        "description: Use only when the user asks to recall or remember something through "
        "the Palimpsest MCP tools. Never store secrets; never recall or save unprompted.\n"
        "---\n\n"
        "# Palimpsest memory\n\n"
        "The `palimpsest` MCP server is configured by `palimpsest install codex`, not by "
        "this plugin. If its tools are absent, tell the user to run `palimpsest install "
        "codex` and stop; do not try to start a server or edit configuration.\n\n"
        "- Use the tools only when the user asks you to recall or remember something. "
        "Do not search or write memory in the background.\n"
        "- Record only durable facts the user has asked you to keep. Never record "
        "credentials, tokens or private keys.\n"
        "- A write that the tools refuse or cannot confirm did not happen; report it as "
        "not saved.\n"
    ).encode("utf-8")


def _readme(version: str) -> bytes:
    return (
        "# Palimpsest for Codex (plugin)\n\n"
        f"Version {version}. A content-only plugin: one skill, one icon, no MCP server, no "
        "hooks, no apps, no settings and no credentials. It needs the local Palimpsest "
        "tools: install the `palimpsest` command, then run `palimpsest install codex`, "
        "which adds a managed `[mcp_servers.palimpsest]` block to `$CODEX_HOME/config.toml`. "
        "`palimpsest uninstall codex` removes that block (only while it is unchanged) and "
        "never deletes memory data. Installing or removing this plugin does not change "
        "the tool configuration.\n\n"
        "Nothing is recalled or saved unless the user asks. Not yet validated by the "
        "Codex client or listed in any directory.\n"
    ).encode("utf-8")


def expected_files(root: Path = ROOT) -> dict[str, bytes]:
    version = project_version(root)
    return {
        MANIFEST_PATH: _manifest(version),
        SKILL_PATH: _skill(),
        ICON_PATH: _icon(root),
        "README.md": _readme(version),
    }


def validate(files: dict[str, bytes]) -> list[str]:
    """Closed-payload rules; returns problems (empty means acceptable)."""
    problems = [f"unexpected file {n}" for n in sorted(set(files) - set(GENERATED))]
    problems += [f"missing {n}" for n in sorted(set(GENERATED) - set(files))]
    if sorted(n for n in files if n.startswith(".codex-plugin/")) != [MANIFEST_PATH]:
        problems.append(".codex-plugin must contain only plugin.json")
    for name, data in sorted(files.items()):
        if name.endswith(".png"):
            continue
        text = data.decode("utf-8", errors="replace")
        for pattern in CREDENTIAL_PATTERNS:
            if pattern.search(text):
                problems.append(f"credential-like content in {name}")
                break
    raw = files.get(MANIFEST_PATH)
    if raw is not None:
        try:
            manifest = json.loads(raw)
        except ValueError:
            return problems + ["manifest is not valid JSON"]
        for key in FORBIDDEN_MANIFEST_KEYS:
            if key in manifest:
                problems.append(f"manifest declares forbidden key {key}")
        if "extensions" in manifest:
            problems.append("manifest declares extensions")
        if not NAME_RE.match(str(manifest.get("name", ""))) or len(manifest["name"]) > LIMITS["name"]:
            problems.append("manifest name is not lowercase-hyphenated or too long")
        if len(manifest.get("keywords", [])) > LIMITS["keywords"]:
            problems.append("too many keywords")
        ui = manifest.get("interface", {})
        for key in ("displayName", "shortDescription", "longDescription", "developerName"):
            if key not in ui or len(ui[key]) > LIMITS[key]:
                problems.append(f"interface.{key} missing or over {LIMITS[key]} characters")
        for key in ("composerIcon", "logo"):
            value = ui.get(key, "")
            if not value.startswith("./") or value[2:] not in files:
                problems.append(f"interface.{key} does not point at a packaged file")
        if manifest.get("skills") != "./skills/":
            problems.append("manifest skills must be ./skills/")
    return problems


def _present(output: Path) -> set[str]:
    if not output.is_dir():
        return set()
    return {p.relative_to(output).as_posix() for p in output.rglob("*")
            if p.is_file() or p.is_symlink()}


def build(output: Path = PLUGIN, root: Path = ROOT) -> None:
    payload = expected_files(root)
    problems = validate(payload)
    if problems:
        raise ValueError("; ".join(problems))
    if output.exists():
        unknown = _present(output) - set(GENERATED)
        if unknown:
            raise ValueError("Refusing to replace unexpected plugin files: "
                             + ", ".join(sorted(unknown)))
        shutil.rmtree(output)
    for name, data in payload.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def check(output: Path = PLUGIN, root: Path = ROOT) -> list[str]:
    payload = expected_files(root)
    problems = [f"unexpected file {n}" for n in sorted(_present(output) - set(payload))]
    for name, data in payload.items():
        target = output / name
        if target.is_symlink() or not target.is_file():
            problems.append(f"missing {name}")
        elif target.read_bytes() != data:
            problems.append(f"drift {name}")
    return problems + validate(payload)


def zip_bytes(files: dict[str, bytes]) -> bytes:
    """Reproducible ZIP: sorted entries, fixed timestamp, fixed modes, no extra fields."""
    import io

    problems = validate(files)
    if problems:
        raise ValueError("; ".join(problems))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, files[name], compress_type=zipfile.ZIP_DEFLATED,
                             compresslevel=9)
    return buffer.getvalue()


def write_zip(target: Path, root: Path = ROOT) -> str:
    data = zip_bytes(expected_files(root))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, default=PLUGIN)
    parser.add_argument("--check", action="store_true", help="verify, do not write")
    parser.add_argument("--zip", type=Path, metavar="FILE", help="write a reproducible ZIP")
    args = parser.parse_args()
    try:
        if args.zip:
            print(f"{write_zip(args.zip)}  {args.zip}")
            return 0
        if args.check:
            problems = check(args.output)
            for problem in problems:
                print(f"build_codex_plugin: {problem}", file=sys.stderr)
            return 1 if problems else 0
        build(args.output)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"build_codex_plugin: {exc}", file=sys.stderr)
        return 1
    print(f"Built Codex plugin at {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
