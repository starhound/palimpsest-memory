"""Bounded, immutable Git refresh planning for explicitly approved repositories.

This module only invokes read-only Git commands. It never checks out a revision or
executes repository hooks, filters, build steps, or other repository code.
"""

from __future__ import annotations

import hashlib
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from palimpsest.domains.repositories.git_inventory import isolated_git_environment
from palimpsest.domains.operations.sensitive_paths import SECRET_FRAGMENTS as SECRET_PARTS
from palimpsest.domains.operations.sensitive_paths import is_sensitive_path

OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
DEFAULT_EXCLUDES = (
    ".git/",
    "node_modules/",
    "vendor/",
    "dist/",
    "build/",
    "__pycache__/",
    ".venv/",
    "venv/",
    "coverage/",
)


@dataclass(frozen=True)
class GitChange:
    status: str
    path: str
    previous_path: str | None = None
    mode: str | None = None
    previous_mode: str | None = None
    old_oid: str | None = None
    new_oid: str | None = None


@dataclass(frozen=True)
class GitSnapshot:
    repository: str
    requested_ref: str
    target_commit: str
    base_commit: str | None
    changes: tuple[GitChange, ...]
    files: tuple[dict, ...]
    reconciled: bool
    truncated_hint: bool = False
    skipped_items: int = 0
    withdrawn_skipped_items: int = 0
    skipped_item_details: tuple[dict, ...] = ()


class GitRefreshError(ValueError):
    pass


class ApprovedGitRepositories:
    """Resolve names only from an operator-owned alias map; never accept caller paths."""

    def __init__(self, aliases: Mapping[str, str | os.PathLike], *, limits=None):
        self.aliases = {
            str(k): Path(v).resolve(strict=True) for k, v in aliases.items()
        }
        self.limits = limits or GitLimits()
        for name, path in self.aliases.items():
            if not name or not path.is_dir() or not (path / ".git").exists():
                raise GitRefreshError(
                    f"invalid approved Git repository alias: {name!r}"
                )

    def refresh(
        self,
        alias: str,
        ref: str,
        *,
        indexed_commit: str | None = None,
        event_commit: str | None = None,
        event_truncated: bool = False,
        acl_grants=None,
        path_identities=None,
    ) -> GitSnapshot:
        if alias not in self.aliases:
            raise GitRefreshError("repository alias is not approved")
        if (
            not isinstance(ref, str)
            or len(ref) > 512
            or ref.startswith("-")
            or ".." in ref
            or "\\" in ref
            or "\x00" in ref
        ):
            raise GitRefreshError("invalid tracked ref")
        root = self.aliases[alias]
        env = _git_env()
        target = (
            _git(root, ["rev-parse", "--verify", f"{ref}^{{commit}}"], env, self.limits)
            .decode()
            .strip()
        )
        if not OID_RE.fullmatch(target):
            raise GitRefreshError("Git returned invalid target commit")
        base = (
            indexed_commit
            if indexed_commit and OID_RE.fullmatch(indexed_commit)
            else None
        )
        if (
            base
            and _git(
                root,
                ["cat-file", "-e", f"{base}^{{commit}}"],
                env,
                self.limits,
                check=False,
            )
            is None
        ):
            base = None
        if base == target:
            return GitSnapshot(alias, ref, target, base, (), (), False, event_truncated)
        changes = (
            _changes(root, base, target, env, self.limits)
            if base
            else _full_changes(root, target, env, self.limits)
        )
        path_identities = path_identities or {}
        files = []
        total = 0
        skipped_items = 0
        withdrawn_skipped_items = 0
        skipped_item_details = []

        def note_skip(path, reason, *, show_path=True):
            if len(skipped_item_details) >= 50:
                return
            skipped_item_details.append(
                {
                    "path": path if show_path else None,
                    "stage": "eligibility",
                    "reason_code": reason,
                }
            )

        for change in changes:
            if not admitted_path(change.path, self.limits):
                skipped_items += 1
                note_skip(change.path, "excluded-path", show_path=False)
                old_identity = path_identities.get(
                    change.previous_path or change.path,
                    change.previous_path or change.path,
                )
                if change.status != "A":
                    withdrawn_skipped_items += 1
                    files.append(
                        {
                            "path": change.path,
                            "previous_path": change.previous_path,
                            "status": "D",
                            "revision": target,
                            "external_id": old_identity,
                            "source_key": alias,
                            "title": change.path,
                            "mime_type": _mime(change.path),
                            "acl": list(acl_grants or []),
                            "deleted": True,
                            "content": b"",
                            "metadata": {"commit": target, "excluded": True},
                        }
                    )
                continue
            if change.status == "D":
                files.append(
                    {
                        "path": change.path,
                        "previous_path": None,
                        "status": "D",
                        "revision": target,
                        "external_id": path_identities.get(change.path, change.path),
                        "source_key": alias,
                        "title": change.path,
                        "mime_type": _mime(change.path),
                        "acl": list(acl_grants or []),
                        "deleted": True,
                        "content": b"",
                        "metadata": {"commit": target},
                    }
                )
                continue
            if change.mode == "120000":  # Never follow or index symlink targets.
                skipped_items += 1
                note_skip(change.path, "symlink")
                old_identity = path_identities.get(
                    change.previous_path or change.path,
                    change.previous_path or change.path,
                )
                if change.status != "A":
                    withdrawn_skipped_items += 1
                    files.append(
                        {
                            "path": change.path,
                            "previous_path": change.previous_path,
                            "status": "D",
                            "revision": target,
                            "external_id": old_identity,
                            "source_key": alias,
                            "title": change.path,
                            "mime_type": _mime(change.path),
                            "acl": list(acl_grants or []),
                            "deleted": True,
                            "content": b"",
                            "metadata": {"commit": target, "excluded": "symlink"},
                        }
                    )
                continue
            if change.mode and change.mode not in ("100644", "100755"):
                skipped_items += 1
                note_skip(change.path, "file-mode")
                old_identity = path_identities.get(
                    change.previous_path or change.path,
                    change.previous_path or change.path,
                )
                if change.status != "A":
                    withdrawn_skipped_items += 1
                    files.append(
                        {
                            "path": change.path,
                            "previous_path": change.previous_path,
                            "status": "D",
                            "revision": target,
                            "external_id": old_identity,
                            "source_key": alias,
                            "title": change.path,
                            "mime_type": _mime(change.path),
                            "acl": list(acl_grants or []),
                            "deleted": True,
                            "content": b"",
                            "metadata": {"commit": target, "excluded": "file-mode"},
                        }
                    )
                continue
            if not change.new_oid or change.new_oid == "0" * len(target):
                skipped_items += 1
                note_skip(change.path, "missing-blob")
                if change.status != "A":
                    withdrawn_skipped_items += 1
                    files.append(
                        _tombstone(
                            change,
                            alias,
                            target,
                            path_identities,
                            acl_grants,
                            "missing-blob",
                        )
                    )
                continue
            if (
                _blob_size(root, change.new_oid, env, self.limits)
                > self.limits.max_blob_bytes
            ):
                skipped_items += 1
                note_skip(change.path, "oversize")
                if change.status != "A":
                    withdrawn_skipped_items += 1
                    files.append(
                        _tombstone(
                            change,
                            alias,
                            target,
                            path_identities,
                            acl_grants,
                            "oversize",
                        )
                    )
                continue
            content = _blob(root, change.new_oid, env, self.limits)
            total += len(content)
            if total > self.limits.max_total_bytes:
                raise GitRefreshError("Git refresh total-byte limit exceeded")
            # Only strict UTF-8 text is admitted to the textual source parser.
            if not admitted_utf8_text(content):
                skipped_items += 1
                note_skip(change.path, "binary-or-invalid-utf8")
                if change.status != "A":
                    withdrawn_skipped_items += 1
                    files.append(
                        _tombstone(
                            change,
                            alias,
                            target,
                            path_identities,
                            acl_grants,
                            "binary",
                        )
                    )
                continue
            files.append(
                {
                    "path": change.path,
                    "previous_path": change.previous_path,
                    "status": change.status,
                    "mode": change.mode,
                    "blob_oid": change.new_oid,
                    "content": content,
                    "content_hash": hashlib.sha256(content).hexdigest(),
                    # A detected rename keeps its previous source identity; path is
                    # the independently mutable citation locator.
                    "revision": target,
                    "external_id": path_identities.get(
                        change.previous_path, change.previous_path
                    )
                    if change.previous_path
                    else path_identities.get(change.path, change.path),
                    "source_key": alias,
                    "title": change.path,
                    "mime_type": _mime(change.path),
                    "acl": list(acl_grants or []),
                    "deleted": False,
                    "metadata": {"commit": target, "blob_oid": change.new_oid},
                }
            )
        return GitSnapshot(
            alias,
            ref,
            target,
            base,
            tuple(changes),
            tuple(files),
            base is None,
            event_truncated,
            skipped_items,
            withdrawn_skipped_items,
            tuple(skipped_item_details),
        )


def _tombstone(change, alias, target, path_identities, acl_grants, reason):
    old_path = change.previous_path or change.path
    return {
        "path": change.path,
        "previous_path": change.previous_path,
        "status": "D",
        "revision": target,
        "external_id": path_identities.get(old_path, old_path),
        "source_key": alias,
        "title": change.path,
        "mime_type": _mime(change.path),
        "acl": list(acl_grants or []),
        "deleted": True,
        "content": b"",
        "metadata": {"commit": target, "excluded": reason},
    }


def admitted_utf8_text(content):
    if not isinstance(content, bytes) or b"\x00" in content:
        return False
    try:
        content.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return False
    return True


@dataclass(frozen=True)
class GitLimits:
    max_paths: int = 20000
    max_path_bytes: int = 4_000_000
    max_blob_bytes: int = 2_000_000
    max_total_bytes: int = 32_000_000
    timeout_seconds: float = 15.0
    max_rename_similarity: int = 50
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES


def admitted_path(path: str, limits: GitLimits) -> bool:
    if (
        not path
        or len(path.encode("utf-8", "surrogateescape")) > 4096
        or path.startswith("/")
        or "\\" in path
    ):
        return False
    parts = path.split("/")
    if any(
        p in ("", ".", "..") or (p.startswith(".") and p.lower() in SECRET_PARTS)
        for p in parts
    ):
        return False
    if is_sensitive_path(path):
        return False
    if any(path.startswith(x) or ("/" + x) in ("/" + path) for x in limits.excludes):
        return False
    if len(path.encode("utf-8", "surrogateescape")) + 1 > limits.max_path_bytes:
        return False
    return True


def _git_env():
    env = isolated_git_environment()
    env.update(
        {
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
        }
    )
    return env


def _git(root, args, env, limits, check=True):
    argv = ["git", "-C", str(root), "--no-pager", *args]
    if "blob" in args:
        cap = limits.max_blob_bytes + 1
    elif "ls-tree" in args or "diff-tree" in args:
        cap = limits.max_path_bytes + limits.max_paths * 256 + 1
    else:
        cap = 4096
    try:
        child = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except OSError:
        raise GitRefreshError("Git executable unavailable") from None
    deadline = time.monotonic() + limits.timeout_seconds
    output = bytearray()
    completed = False
    try:
        with selectors.DefaultSelector() as selector:
            descriptor = child.stdout.fileno()
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise GitRefreshError("Git refresh deadline exceeded")
                try:
                    chunk = os.read(descriptor, min(65536, cap - len(output) + 1))
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > cap:
                    raise GitRefreshError("Git refresh output limit exceeded")
        try:
            status = child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise GitRefreshError("Git refresh deadline exceeded") from None
        completed = True
    finally:
        if not completed:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()
        child.stdout.close()
    if check and status:
        raise GitRefreshError("Git refresh command failed")
    return bytes(output) if status == 0 else None


def _changes(root, base, target, env, limits):
    # --raw -z gives mode/object IDs and NUL-delimited paths, including renames.
    raw = _git(
        root,
        [
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--raw",
            "-z",
            "-M" + str(limits.max_rename_similarity),
            base,
            target,
        ],
        env,
        limits,
    )
    fields = raw.split(b"\x00")
    changes = []
    i = 0
    while i < len(fields) and fields[i]:
        meta = fields[i].decode("ascii", "strict")
        i += 1
        m = re.fullmatch(r":(\d{6}) (\d{6}) ([0-9a-f]+) ([0-9a-f]+) ([A-Z])(\d*)", meta)
        if not m:
            raise GitRefreshError("invalid Git delta framing")
        oldmode, newmode, oldoid, newoid, status, _score = m.groups()
        p1 = fields[i].decode("utf-8", "surrogateescape")
        i += 1
        p2 = None
        if status in ("R", "C"):
            p2 = fields[i].decode("utf-8", "surrogateescape")
            i += 1
        changes.append(
            GitChange(
                "R" if status == "R" else status,
                p2 or p1,
                p1 if p2 else None,
                newmode,
                oldmode,
                oldoid,
                newoid,
            )
        )
        if len(changes) > limits.max_paths:
            raise GitRefreshError("Git refresh path limit exceeded")
    return tuple(changes)


def _full_changes(root, target, env, limits):
    raw = _git(root, ["ls-tree", "-r", "-z", "--full-tree", target], env, limits)
    changes = []
    for field in raw.split(b"\x00"):
        if not field:
            continue
        head, path = field.split(b"\t", 1)
        mode, kind, oid = head.decode("ascii").split(" ")
        if kind == "blob":
            changes.append(
                GitChange(
                    "A", path.decode("utf-8", "surrogateescape"), mode=mode, new_oid=oid
                )
            )
        if len(changes) > limits.max_paths:
            raise GitRefreshError("Git refresh path limit exceeded")
    return tuple(changes)


def _blob_size(root, oid, env, limits):
    result = _git(root, ["cat-file", "-s", oid], env, limits)
    try:
        size = int(result.strip())
    except ValueError:
        raise GitRefreshError("invalid Git blob size") from None
    return size


def _blob(root, oid, env, limits):
    result = _git(root, ["cat-file", "blob", oid], env, limits)
    if len(result) > limits.max_blob_bytes:
        raise GitRefreshError("Git blob size changed during read")
    return result


def text_mime(path):
    return (
        "text/markdown" if path.lower().endswith((".md", ".markdown")) else "text/plain"
    )


def _mime(path):
    return text_mime(path)
