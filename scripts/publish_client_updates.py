#!/usr/bin/env python3
"""Turn a verified release tag into reviewable client-update proposals.

Hermes and Claude Code both take plugin updates from a *pinned, reviewed*
catalog entry. This tool is the release-side half of that path. It never
publishes, pushes, opens a pull request or writes outside the paths it is given.

``propose``  resolves an immutable stable tag to its commit, verifies that the
             tagged tree is self-consistent (versions agree and both generated
             plugins equal their canonical sources), and emits:
               * a Hermes catalog entry for a pull request to NousResearch/hermes-agent;
               * a Claude Code marketplace file pinned to the same commit for a
                 reviewed pull request to this repository.
``status``   reads only public state and reports how far each proposal has
             travelled. Reaching a catalog or marketplace is not the same thing
             as a user receiving the plugin; no state here asserts the latter.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import build_claude_code_plugin as claude_plugin  # noqa: E402
from scripts import build_hermes_plugin as hermes_plugin  # noqa: E402

SCHEMA = "palimpsest.client-updates.v1"
GENERATOR = "palimpsest-client-updates"
REPOSITORY = "https://github.com/starhound/palimpsest-memory"
CLONE_URL = REPOSITORY + ".git"
HERMES_SUBDIR = "integrations/hermes/plugin"
CLAUDE_SUBDIR = claude_plugin.PLUGIN_RELATIVE
MARKETPLACE_PATH = ".claude-plugin/marketplace.json"
MARKETPLACE_NAME = "palimpsest"
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LIVE_HERMES_CATALOG = "https://hermes-agent.nousresearch.com/docs/api/plugin-catalog.json"
LIVE_MARKETPLACE = (
    "https://raw.githubusercontent.com/starhound/palimpsest-memory/main/" + MARKETPLACE_PATH
)
MAX_FETCH_BYTES = 16 * 1024 * 1024
DESCRIPTION = "Palimpsest memory provider for a scoped loopback authority"


class ReleaseError(Exception):
    """A release or proposal precondition failed; nothing was written."""


def version_tuple(version: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        raise ReleaseError(f"not a stable x.y.z version: {version!r}")
    return (int(match[1]), int(match[2]), int(match[3]))


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise ReleaseError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def resolve_release(repo: Path, tag: str, require_reachable_from: str | None) -> str:
    """The commit a stable tag points at; refuses anything mutable or unreviewed."""
    if not TAG_RE.match(tag):
        raise ReleaseError(f"{tag!r} is not a stable vX.Y.Z tag (release candidates are refused)")
    try:
        sha = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    except ReleaseError:
        sha = ""
    if not SHA_RE.match(sha):
        raise ReleaseError(f"tag {tag} does not resolve to a commit")
    if require_reachable_from:
        probe = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, require_reachable_from],
            capture_output=True,
            check=False,
        )
        if probe.returncode:
            raise ReleaseError(f"{tag} ({sha[:12]}) is not reachable from {require_reachable_from}")
    return sha


def extract_commit(repo: Path, sha: str, destination: Path) -> None:
    """Export the tagged tree as data; nothing from it is executed or imported."""
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", sha], capture_output=True, check=False
    )
    if archive.returncode:
        raise ReleaseError(f"git archive failed: {archive.stderr.decode(errors='replace').strip()}")
    destination.mkdir(parents=True, exist_ok=True)
    spool = destination.parent / (destination.name + ".tar")
    spool.write_bytes(archive.stdout)
    try:
        with tarfile.open(spool) as handle:
            handle.extractall(destination, filter="data")
    finally:
        spool.unlink()


def _hermes_expected(root: Path) -> dict[str, bytes]:
    version = claude_plugin.project_version(root)
    payload = {}
    for name, source in hermes_plugin.SOURCES.items():
        path = root / source.relative_to(hermes_plugin.ROOT)
        if not path.is_file():
            raise ReleaseError(f"tagged tree is missing plugin source {path.relative_to(root)}")
        payload[name] = path.read_bytes()
    payload["plugin.yaml"] = hermes_plugin._manifest(version)
    payload["README.md"] = hermes_plugin._readme()
    return payload


def verify_tree(root: Path, version: str) -> None:
    """Fail unless both plugins in *root* are exactly what the release builds."""
    declared = claude_plugin.project_version(root)
    if declared != version:
        raise ReleaseError(f"tag is {version} but pyproject.toml declares {declared}")
    plugin = root / HERMES_SUBDIR
    for name, data in _hermes_expected(root).items():
        target = plugin / name
        if target.is_symlink() or not target.is_file() or target.read_bytes() != data:
            raise ReleaseError(f"Hermes plugin {name} does not match its release build")
    extra = {p.name for p in plugin.iterdir()} - hermes_plugin.GENERATED - {"__pycache__"}
    if extra:
        raise ReleaseError("Hermes plugin has unexpected files: " + ", ".join(sorted(extra)))
    problems = claude_plugin.check(root / CLAUDE_SUBDIR, root)
    if problems:
        raise ReleaseError("Claude Code plugin does not match its release build: " + "; ".join(problems))


def hermes_entry(version: str, sha: str) -> dict:
    return {
        "name": "palimpsest",
        "repo": REPOSITORY,
        "sha": sha,
        "subdir": HERMES_SUBDIR,
        "description": DESCRIPTION,
        "maintainer": "starhound",
        "tier": "community",
        "category": "memory",
        "requires_hermes": ">=1.0.0",
        "docs_url": REPOSITORY + "/blob/" + sha + "/docs/site/hermes-credentials.md",
        "version": version,
        "capabilities": {
            "provides_tools": [],
            "provides_hooks": [],
            "provides_middleware": [],
            "requires_env": [name for name, _required, _secret in hermes_plugin.ENVIRONMENT],
        },
    }


def render_catalog_yaml(entry: dict) -> str:
    """Deterministic YAML; every scalar is a JSON string, which YAML accepts."""
    lines = []
    for key, value in entry.items():
        if key == "capabilities":
            lines.append("capabilities:")
            for name, items in value.items():
                if items:
                    lines.append(f"  {name}:")
                    lines.extend(f"    - {json.dumps(item)}" for item in items)
                else:
                    lines.append(f"  {name}: []")
        else:
            lines.append(f"{key}: {json.dumps(value)}")
    return "\n".join(lines) + "\n"


def marketplace_document(version: str, sha: str, tag: str, clone_url: str = CLONE_URL) -> dict:
    return {
        "name": MARKETPLACE_NAME,
        "owner": {"name": "Wesley Reid"},
        "description": "Palimpsest memory plugins for Claude Code, pinned to release commits.",
        "plugins": [
            {
                "name": claude_plugin.NAME,
                "source": {
                    "source": "git-subdir",
                    "url": clone_url,
                    "path": CLAUDE_SUBDIR,
                    "ref": tag,
                    "sha": sha,
                },
                "description": "Palimpsest memory over MCP for Claude Code.",
                "version": version,
                "category": "memory",
                "metadata": {
                    "generator": GENERATOR,
                    "release_tag": tag,
                    "release_sha": sha,
                },
            }
        ],
    }


def _entry_of(document: dict) -> dict | None:
    plugins = document.get("plugins")
    if not isinstance(plugins, list):
        return None
    for item in plugins:
        if isinstance(item, dict) and item.get("name") == claude_plugin.NAME:
            return item
    return None


def reconcile_marketplace(existing_text: str | None, proposed: dict) -> dict:
    """Check *proposed* against a prior marketplace file this tool owns.

    A file the tool did not write is never replaced; the same version never
    moves to another commit; versions never go backwards.
    """
    if existing_text is None:
        return proposed
    try:
        existing = json.loads(existing_text)
    except ValueError as exc:
        raise ReleaseError(f"existing marketplace file is not valid JSON: {exc}") from exc
    prior = _entry_of(existing) if isinstance(existing, dict) else None
    owned = (
        isinstance(existing, dict)
        and existing.get("name") == MARKETPLACE_NAME
        and prior is not None
        and isinstance(prior.get("metadata"), dict)
        and prior["metadata"].get("generator") == GENERATOR
        and len(existing.get("plugins", [])) == 1
    )
    if not owned:
        raise ReleaseError("existing marketplace file is not managed by this tool; refusing to overwrite")
    new = _entry_of(proposed)
    assert new is not None
    old_version, new_version = prior.get("version", ""), new["version"]
    old_sha = (prior.get("source") or {}).get("sha")
    new_sha = new["source"]["sha"]
    if version_tuple(new_version) < version_tuple(old_version):
        raise ReleaseError(f"refusing downgrade {old_version} -> {new_version}")
    if new_version == old_version and old_sha != new_sha:
        raise ReleaseError(
            f"version {new_version} is already published at {old_sha}; a release never moves"
        )
    return proposed


OWNED_OUTPUT_FILES = (
    "client-updates.json",
    "PROPOSAL.md",
    "hermes-catalog/palimpsest.yaml",
    "claude-code/marketplace.json",
)
OWNED_OUTPUT_DIRS = ("hermes-catalog", "claude-code")


def verify_published(repo: Path, tag: str, sha: str, remote: str) -> None:
    """Refuse a tag the canonical remote does not publish at exactly *sha*."""
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "--tags", remote, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise ReleaseError(f"cannot verify {tag} against {remote}: {result.stderr.strip() or 'ls-remote failed'}")
    refs = {}
    for line in result.stdout.splitlines():
        value, _, name = line.partition("\t")
        refs[name] = value
    published = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if not published:
        raise ReleaseError(f"tag {tag} is not published at {remote}; use --local-candidate for an unpublished tag")
    if published != sha:
        raise ReleaseError(f"tag {tag} is {sha[:12]} locally but {published[:12]} at {remote}; refusing")


RELEASE_API = "https://api.github.com/repos/starhound/palimpsest-memory/releases/tags/"


def verify_release(repo: Path, tag: str, sha: str, *, fetch_json=None) -> None:
    """Production gate: the canonical repository publishes *tag* at *sha* as a stable GitHub release."""
    verify_published(repo, tag, sha, CLONE_URL)
    release = (fetch_json or _fetch_json)(RELEASE_API + tag)
    if not isinstance(release, dict):
        raise ReleaseError(f"cannot verify a published GitHub release for {tag}")
    if release.get("tag_name") != tag:
        raise ReleaseError(f"GitHub release for {tag} reports tag {release.get('tag_name')!r}")
    if release.get("draft") or release.get("prerelease"):
        raise ReleaseError(f"GitHub release {tag} is a draft or prerelease; only stable published releases are proposed")


def check_output(output: Path) -> None:
    """Accept only a missing, empty or previously generated output directory."""
    if not output.exists() and not output.is_symlink():
        return
    if output.is_symlink() or not output.is_dir():
        raise ReleaseError(f"{output} is not a plain directory; refusing to write")
    entries = list(output.rglob("*"))
    if not entries:
        return
    if any(entry.is_symlink() for entry in entries):
        raise ReleaseError(f"{output} contains a symlink; refusing to write")
    try:
        previous = json.loads((output / "client-updates.json").read_text(encoding="utf-8"))
        generated = isinstance(previous, dict) and previous.get("schema") == SCHEMA
    except (OSError, ValueError):
        generated = False
    owned = set(OWNED_OUTPUT_FILES) | set(OWNED_OUTPUT_DIRS)
    foreign = sorted(e.relative_to(output).as_posix() for e in entries if e.relative_to(output).as_posix() not in owned)
    if not generated or foreign:
        extra = f" (unrecognised: {', '.join(foreign[:3])})" if foreign else ""
        raise ReleaseError(f"{output} is not a previous proposal generated by this tool{extra}; refusing to write")


def clear_owned_output(output: Path) -> None:
    """Remove only the files this tool writes; never a recursive delete."""
    for name in OWNED_OUTPUT_FILES:
        (output / name).unlink(missing_ok=True)
    for name in OWNED_OUTPUT_DIRS:
        try:
            (output / name).rmdir()
        except OSError:
            pass


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def propose(
    repo: Path,
    tag: str,
    output: Path,
    *,
    marketplace_file: Path | None = None,
    require_reachable_from: str | None = "origin/main",
    clone_url: str = CLONE_URL,
    local_candidate: bool = False,
    publication_check=None,
) -> dict:
    """Verify *tag* and write proposals under *output*. Returns the manifest."""
    sha = resolve_release(repo, tag, require_reachable_from)
    if local_candidate:
        if marketplace_file is not None:
            raise ReleaseError("--local-candidate cannot write a marketplace file; it is outside the publication path")
    else:
        # Production proposals are tied to the canonical GitHub release. The
        # injectable check exists for hermetic tests only; the CLI cannot reach it.
        (publication_check or verify_release)(repo, tag, sha)
    version = tag[1:]
    marker = output / "client-updates.json"
    check_output(output)
    with tempfile.TemporaryDirectory(prefix="palimpsest-client-updates-") as scratch:
        tree = Path(scratch) / "tree"
        extract_commit(repo, sha, tree)
        verify_tree(tree, version)
        hermes_files = _hermes_expected(tree)
        claude_files = claude_plugin.expected_files(tree)
    proposed = marketplace_document(version, sha, tag, clone_url)
    existing = None
    if marketplace_file is not None and marketplace_file.exists():
        existing = marketplace_file.read_text(encoding="utf-8")
    reconcile_marketplace(existing, proposed)
    catalog = render_catalog_yaml(hermes_entry(version, sha)).encode()
    marketplace = (json.dumps(proposed, indent=2) + "\n").encode()
    clear_owned_output(output)
    _write_new(output / "hermes-catalog" / "palimpsest.yaml", catalog)
    _write_new(output / "claude-code" / "marketplace.json", marketplace)
    if marketplace_file is not None:
        _write_new(marketplace_file, marketplace)
    manifest = {
        "schema": SCHEMA,
        "version": version,
        "tag": tag,
        "sha": sha,
        "payload_sha256": {
            "hermes": {name: _digest(data) for name, data in sorted(hermes_files.items())},
            "claude_code": {name: _digest(data) for name, data in sorted(claude_files.items())},
        },
        "hermes": {
            "state": "proposal_not_submitted",
            "entry": "hermes-catalog/palimpsest.yaml",
            "entry_sha256": _digest(catalog),
            "reaches_users_when": (
                "a maintainer merges this entry into NousResearch/hermes-agent "
                "plugin-catalog/palimpsest.yaml AND the user runs "
                "`hermes plugins update palimpsest` (or has opted in to "
                "`hermes plugins auto-update on`)"
            ),
        },
        "claude_code": {
            "state": "proposal_not_merged",
            "marketplace": "claude-code/marketplace.json",
            "marketplace_sha256": _digest(marketplace),
            "reaches_users_when": (
                "this marketplace file is merged to the repository's main branch AND the "
                "user's Claude Code refreshes the marketplace and updates the plugin "
                "(`claude plugin update palimpsest@palimpsest`, or marketplace autoUpdate)"
            ),
        },
        "published": not local_candidate,
        "users_received": False,
    }
    _write_new(marker, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
    _write_new(output / "PROPOSAL.md", render_proposal(manifest).encode())
    return manifest


def render_proposal(manifest: dict) -> str:
    version, sha, tag = manifest["version"], manifest["sha"], manifest["tag"]
    return (
        f"# Palimpsest {version} client updates (proposal)\n\n"
        f"Release `{tag}` resolves to `{sha}`. Nothing below has been submitted, merged or "
        "published by this tool. **No user receives an update until the later gate for that "
        "host is passed.**\n\n"
        "## Hermes (`hermes plugins`)\n\n"
        "1. Run `hermes plugins validate integrations/hermes/plugin --install-deps "
        f"--catalog-entry hermes-catalog/palimpsest.yaml` in a checkout of `{sha}`.\n"
        "2. Open a pull request to `NousResearch/hermes-agent` that adds or bumps "
        "`plugin-catalog/palimpsest.yaml` with the file in `hermes-catalog/`. "
        "That review is human-merged and not under this project's control; the pull "
        "request is **pending catalog review** until it merges.\n"
        "3. After the merge and the next catalog publication, a user receives the update by "
        "running `hermes plugins update palimpsest`; with `hermes plugins auto-update on` "
        "(opt-in, host-wide) Hermes applies it on its own update check, except that a "
        "widened pin or new capabilities are never accepted unattended.\n\n"
        "## Claude Code (`claude plugin`)\n\n"
        "1. Open a pull request to this repository with `claude-code/marketplace.json` as "
        "`.claude-plugin/marketplace.json`. The `sha` pin, not the branch, fixes the "
        "delivered bytes.\n"
        "2. After it merges, a user receives the update through "
        "`claude plugin marketplace update palimpsest` then "
        "`claude plugin update palimpsest@palimpsest`, or on session start when the "
        "marketplace has auto-update turned on (off by default for third-party "
        "marketplaces). `/reload-plugins` applies it in a running session.\n\n"
        "Installs made any other way (`palimpsest install claude|hermes`, "
        "a hand-copied directory, a Git URL install) are not updated by either path.\n"
    )


def _fetch_json(url: str, timeout: float = 10.0) -> dict | None:
    request = urllib.request.Request(url, headers={"User-Agent": "palimpsest-client-updates"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body = response.read(MAX_FETCH_BYTES + 1)
        if len(body) > MAX_FETCH_BYTES:
            return None
        data = json.loads(body)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def classify(published_sha: str | None, release_sha: str) -> str:
    if published_sha is None:
        return "not_listed"
    return "listed_at_release" if published_sha == release_sha else "listed_other_commit"


def status(
    manifest: dict,
    *,
    fetch_json=_fetch_json,
    catalog_url: str = LIVE_HERMES_CATALOG,
    marketplace_url: str = LIVE_MARKETPLACE,
) -> dict:
    """Public, read-only progress of a proposal. Never claims user receipt."""
    release = manifest["sha"]
    catalog = fetch_json(catalog_url)
    entry = None
    if isinstance(catalog, dict):
        entry = next(
            (e for e in catalog.get("entries", []) if isinstance(e, dict) and e.get("name") == "palimpsest"),
            None,
        )
    marketplace = fetch_json(marketplace_url)
    plugin = _entry_of(marketplace) if isinstance(marketplace, dict) else None
    return {
        "version": manifest["version"],
        "hermes_catalog": (
            "unreachable"
            if catalog is None
            else classify(entry.get("sha") if entry else None, release)
        ),
        "claude_marketplace": (
            "unreachable"
            if marketplace is None
            else classify((plugin or {}).get("source", {}).get("sha") if plugin else None, release)
        ),
        "users_received": "unknown: only a client's own install record can show receipt",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("propose", help="verify a release tag and write proposals")
    one.add_argument("--tag", required=True)
    one.add_argument("--repo", type=Path, default=ROOT)
    one.add_argument("--output", type=Path, required=True)
    one.add_argument(
        "--marketplace-file",
        type=Path,
        help="also write this marketplace file (for a reviewed pull request)",
    )
    one.add_argument("--reachable-from", default="origin/main")
    one.add_argument(
        "--local-candidate",
        action="store_true",
        help="allow a tag the canonical GitHub release does not publish; the output is marked unpublished and no marketplace file is written",
    )
    two = sub.add_parser("status", help="report public progress of a proposal")
    two.add_argument("--proposal", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "propose":
            manifest = propose(
                args.repo,
                args.tag,
                args.output,
                marketplace_file=args.marketplace_file,
                require_reachable_from=args.reachable_from,
                local_candidate=args.local_candidate,
            )
            print(json.dumps({k: manifest[k] for k in ("version", "tag", "sha", "users_received")}))
            print(f"wrote proposals under {args.output} (nothing submitted or published)")
            return 0
        manifest = json.loads((args.proposal / "client-updates.json").read_text())
        print(json.dumps(status(manifest), indent=2))
        return 0
    except ReleaseError as exc:
        print(f"publish_client_updates: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
