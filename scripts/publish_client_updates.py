#!/usr/bin/env python3
"""Turn a verified release tag into reviewable client-update proposals.

Hermes and Claude Code both take plugin updates from a *pinned, reviewed*
catalog entry. This tool is the release-side half of that path. It never
publishes, pushes, opens a pull request or writes outside the paths it is given.

``propose``  resolves a stable tag to its commit, requires the canonical GitHub
             repository to confirm a published, immutable release whose tag
             points at that same commit (``--local-candidate`` is a labelled,
             non-production rehearsal; there is no way to point verification at
             another remote), verifies that the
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

from palimpsest import updater as release_updater  # noqa: E402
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
    for name, source in {**hermes_plugin.SOURCES, **hermes_plugin.UI_SOURCES}.items():
        path = root / source.relative_to(hermes_plugin.ROOT)
        if not path.is_file():
            raise ReleaseError(f"tagged tree is missing plugin source {path.relative_to(root)}")
        payload[name] = path.read_bytes()
    # Mirror build_hermes_plugin.build(): the panel manifest is stamped, not copied.
    payload["dashboard/manifest.json"] = hermes_plugin._panel_manifest(payload["dashboard/manifest.json"], version)
    payload["plugin.yaml"] = hermes_plugin._manifest(version)
    payload["README.md"] = hermes_plugin._readme()
    return payload


def verify_tree(root: Path, version: str) -> None:
    """Fail unless both plugins in *root* are exactly what the release builds."""
    declared = claude_plugin.project_version(root)
    if declared != version:
        raise ReleaseError(f"tag is {version} but pyproject.toml declares {declared}")
    plugin = root / HERMES_SUBDIR
    expected = _hermes_expected(root)
    for name, data in expected.items():
        target = plugin / name
        if target.is_symlink() or not target.is_file() or target.read_bytes() != data:
            raise ReleaseError(f"Hermes plugin {name} does not match its release build")
    # Compare full relative paths: the plugin has nested directories
    # (dashboard/, desktop/), so top-level names would flag every release.
    found = {
        entry.relative_to(plugin).as_posix()
        for entry in plugin.rglob("*")
        if not entry.is_dir() and "__pycache__" not in entry.parts
    }
    extra = found - set(expected)
    if extra:
        raise ReleaseError("Hermes plugin has unexpected files: " + ", ".join(sorted(extra)))
    problems = claude_plugin.check(root / CLAUDE_SUBDIR, root)
    if problems:
        raise ReleaseError("Claude Code plugin does not match its release build: " + "; ".join(problems))


def hermes_entry(version: str, sha: str, tree: Path | None = None) -> dict:
    image = "docs/site/assets/hermes-catalog.png"
    artwork = {}
    if tree is not None and (tree / image).is_file():
        artwork["image"] = f"https://raw.githubusercontent.com/starhound/palimpsest-memory/{sha}/{image}"
    return {
        **artwork,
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


def _check_repository(payload) -> None:
    if (
        not isinstance(payload, dict)
        or payload.get("id") != release_updater.REPOSITORY_ID
        or payload.get("full_name") != release_updater.REPOSITORY
        or payload.get("private") is not False
    ):
        raise ReleaseError("canonical repository identity did not match")


def verify_canonical_release(tag: str, local_sha: str) -> dict:
    """Confirm with the canonical public repository that *tag* is a published,
    immutable, stable release whose tag points at *local_sha*.

    Reuses the updater's release validation (repository identity, draft,
    prerelease, immutable, canonical URLs) and requires the tag ref (peeled
    through annotated tag objects) to equal *local_sha*. Read-only. The remote is
    fixed to the canonical repository; a git remote that merely has the ref is
    never accepted. Tags are mutable in git: the proposal pins the commit SHA, and
    immutability rests on the GitHub release being immutable.
    """
    get = release_updater._http_json  # allow-listed HTTPS client; no injectable remote
    api = f"{release_updater.API_ROOT}/repos/{release_updater.REPOSITORY}"
    try:
        _check_repository(get(api))
        release = release_updater._select_release(get(f"{api}/releases/tags/{tag}"))
        if release.tag != tag:
            raise ReleaseError(f"canonical release tag {release.tag} is not {tag}")
        ref = get(f"{api}/git/ref/tags/{tag}")
        obj = ref.get("object") if isinstance(ref, dict) else None
        for _ in range(4):  # lightweight tag -> commit; annotated tag -> tag object -> commit
            if not isinstance(obj, dict) or not SHA_RE.match(str(obj.get("sha", ""))):
                raise ReleaseError(f"canonical tag {tag} has no valid target")
            if obj.get("type") == "commit":
                break
            if obj.get("type") != "tag":
                raise ReleaseError(f"canonical tag {tag} does not point at a commit")
            nested = get(f"{api}/git/tags/{obj['sha']}")
            obj = nested.get("object") if isinstance(nested, dict) else None
        else:
            raise ReleaseError(f"canonical tag {tag} is nested too deeply")
    except release_updater.UpdateError as exc:
        raise ReleaseError(f"canonical release verification failed: {exc}") from exc
    if obj.get("type") != "commit" or obj["sha"] != local_sha:
        raise ReleaseError(
            f"local {tag} is {local_sha[:12]} but the canonical repository's {tag} is "
            f"{str(obj.get('sha'))[:12]}; refusing to propose it"
        )
    return {"release_id": release.id, "tag": release.tag}


def check_output(output: Path) -> None:
    """Accept only a missing or empty directory; existing contents are never touched."""
    if not output.exists() and not output.is_symlink():
        return
    if output.is_symlink() or not output.is_dir() or any(output.iterdir()):
        raise ReleaseError(f"{output} exists and is not an empty directory; refusing to write")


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
) -> dict:
    """Verify *tag* and write proposals under *output*. Returns the manifest.

    Production mode requires the canonical GitHub repository to confirm a stable,
    immutable, published release for *tag* whose tag ref resolves to the same
    commit. There is no remote parameter. ``local_candidate=True`` skips that,
    marks the output ``production: false`` and cannot write a marketplace file.
    *output* must be absent or an empty directory; nothing in it is ever deleted.
    """
    sha = resolve_release(repo, tag, require_reachable_from)
    canonical = None
    if local_candidate:
        if marketplace_file is not None:
            raise ReleaseError("--local-candidate cannot write a marketplace file; it is outside the publication path")
    else:
        canonical = verify_canonical_release(tag, sha)
    version = tag[1:]
    marker = output / "client-updates.json"
    check_output(output)
    with tempfile.TemporaryDirectory(prefix="palimpsest-client-updates-") as scratch:
        tree = Path(scratch) / "tree"
        extract_commit(repo, sha, tree)
        verify_tree(tree, version)
        hermes_files = _hermes_expected(tree)
        claude_files = claude_plugin.expected_files(tree)
        catalog = render_catalog_yaml(hermes_entry(version, sha, tree)).encode()
    proposed = marketplace_document(version, sha, tag, clone_url)
    existing = None
    if marketplace_file is not None and marketplace_file.exists():
        existing = marketplace_file.read_text(encoding="utf-8")
    reconcile_marketplace(existing, proposed)
    marketplace = (json.dumps(proposed, indent=2) + "\n").encode()
    _write_new(output / "hermes-catalog" / "palimpsest.yaml", catalog)
    if not local_candidate:
        # A candidate must leave no marketplace file that could be copied into
        # .claude-plugin/ by accident; its manifest says production: false, but a
        # file on disk would not.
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
        "claude_code": (
            {
                "state": "not_proposed_local_candidate",
                "marketplace": None,
                "reaches_users_when": "never: a local candidate is not a proposal",
            }
            if local_candidate
            else {
                "state": "proposal_not_merged",
                "marketplace": "claude-code/marketplace.json",
                "marketplace_sha256": _digest(marketplace),
                "reaches_users_when": (
                    "this marketplace file is merged to the repository's main branch AND the "
                    "user's Claude Code refreshes the marketplace and updates the plugin "
                    "(`claude plugin update palimpsest@palimpsest`, or marketplace autoUpdate)"
                ),
            }
        ),
        "published": not local_candidate,
        "mode": "local_candidate" if local_candidate else "canonical",
        "production": not local_candidate,
        "users_received": False,
    }
    if canonical:
        manifest["canonical_release_id"] = canonical["release_id"]
    _write_new(marker, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
    _write_new(output / "PROPOSAL.md", render_proposal(manifest).encode())
    return manifest


def render_proposal(manifest: dict) -> str:
    version, sha, tag = manifest["version"], manifest["sha"], manifest["tag"]
    validate = (
        "Run `hermes plugins validate integrations/hermes/plugin --install-deps "
        f"--catalog-entry hermes-catalog/palimpsest.yaml` in a checkout of `{sha}`."
    )
    other_installs = (
        "Installs made any other way (`palimpsest install claude|hermes`, "
        "a hand-copied directory, a Git URL install) are not updated by either path.\n"
    )
    if not manifest.get("production"):
        # A rehearsal stops at validation: every submission step is omitted, not just discouraged.
        return (
            f"# Palimpsest {version} client updates (local candidate)\n\n"
            "> **LOCAL CANDIDATE - NOT FOR PUBLICATION.** The canonical repository did not "
            "confirm this tag. This output is for validation only; there is nothing to submit.\n\n"
            f"Release `{tag}` resolves to `{sha}`. Nothing was submitted, merged or published, "
            "and no user receives an update from this output.\n\n"
            "## Hermes (`hermes plugins`)\n\n"
            f"1. {validate}\n"
            "2. Stop there. A candidate entry is never a catalog proposal.\n\n"
            "## Claude Code (`claude plugin`)\n\n"
            "A local candidate writes no marketplace file, so there is nothing to check or "
            "submit for Claude Code from this output.\n\n" + other_installs
        )
    return (
        f"# Palimpsest {version} client updates (proposal)\n\n"
        f"Release `{tag}` resolves to `{sha}`. Nothing below has been submitted, merged or "
        "published by this tool. **No user receives an update until the later gate for that "
        "host is passed.**\n\n"
        "## Hermes (`hermes plugins`)\n\n"
        f"1. {validate}\n"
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
        "marketplaces). `/reload-plugins` applies it in a running session.\n\n" + other_installs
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
        help="rehearsal only: skip canonical release verification; output is non-production "
        "and no marketplace file is written",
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
        if manifest.get("production") is not True:
            raise ReleaseError("this proposal is a local candidate, not a verified release")
        print(json.dumps(status(manifest), indent=2))
        return 0
    except ReleaseError as exc:
        print(f"publish_client_updates: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
