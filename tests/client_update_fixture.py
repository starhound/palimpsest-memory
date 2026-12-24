"""Disposable two-release repositories for the client-update tests.

The fixture copies only the files the release tooling reads, then fabricates
releases by changing one provider source and rebuilding both generated plugins
from the fixture's own tree. Nothing here touches the real repository's refs.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = ("Fixture Maintainer", "fixture@example.invalid")
SHARED = (
    "pyproject.toml",
    "integrations/claude_code/icon.png",
    "integrations/hermes/authority.py",
    "integrations/hermes/cli.py",
    "integrations/hermes/authority_store.py",
    "palimpsest/authority_client.py",
    "palimpsest/relationship_policy.py",
    "palimpsest/retrieval.py",
    "palimpsest/redaction.py",
    "integrations/hermes/ui/dashboard/manifest.json",
    "integrations/hermes/ui/dashboard/plugin_api.py",
    "integrations/hermes/ui/dashboard/dist/library-v4.js",
    "integrations/hermes/ui/dashboard/dist/library-v3.css",
    "integrations/hermes/ui/desktop/plugin.js",
)


def git(repo: Path, *args: str) -> str:
    environment = {
        "GIT_AUTHOR_NAME": IDENTITY[0],
        "GIT_AUTHOR_EMAIL": IDENTITY[1],
        "GIT_COMMITTER_NAME": IDENTITY[0],
        "GIT_COMMITTER_EMAIL": IDENTITY[1],
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HOME": str(repo.parent),
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
    )
    return result.stdout.strip()


def rebuild_plugins(repo: Path) -> None:
    """Regenerate both plugin directories from *repo*'s own sources."""
    from scripts import build_claude_code_plugin as claude
    from scripts import publish_client_updates as publish

    hermes_dir = repo / publish.HERMES_SUBDIR
    shutil.rmtree(hermes_dir, ignore_errors=True)
    hermes_dir.mkdir(parents=True)
    for name, data in publish._hermes_expected(repo).items():
        (hermes_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (hermes_dir / name).write_bytes(data)
    claude.build(repo / claude.PLUGIN_RELATIVE, repo)


def init_repo(directory: Path, version: str = "0.17.0") -> Path:
    repo = directory / "palimpsest-fixture"
    for relative in SHARED:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    project = repo / "pyproject.toml"
    project.write_text(
        re.sub(r'(?m)^version = "[^"]+"', f'version = "{version}"', project.read_text(), count=1)
    )
    git(repo, "init", "-q", "-b", "main")
    rebuild_plugins(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"release {version}")
    git(repo, "tag", f"v{version}")
    return repo


def release(repo: Path, version: str, *, annotated: bool = False) -> str:
    """Add a release that changes provider code and bumps the version."""
    project = repo / "pyproject.toml"
    project.write_text(
        re.sub(r'(?m)^version = "[^"]+"', f'version = "{version}"', project.read_text(), count=1)
    )
    retrieval = repo / "palimpsest/retrieval.py"
    retrieval.write_text(retrieval.read_text() + f"\n# release {version}\n")
    rebuild_plugins(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"release {version}")
    if annotated:
        git(repo, "tag", "-a", f"v{version}", "-m", f"v{version}")
    else:
        git(repo, "tag", f"v{version}")
    return git(repo, "rev-parse", f"v{version}^{{commit}}")
