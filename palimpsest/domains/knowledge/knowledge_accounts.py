"""End-user connector account authorization and profile orchestration.

This layer intentionally stores no OAuth tokens. Server integrations provide
opaque credential references and profile descriptors; only a secret resolver
may turn a reference into an in-memory token for an API client.
"""

from __future__ import annotations

import configparser
import datetime
import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from contracts.operations import ContractError

from .knowledge_connectors import (
    ConnectorError,
    GitHubClient,
    GitLabClient,
    GoogleDriveClient,
    OneDriveClient,
    RcloneDocumentConnector,
    rclone_executable,
)
from .knowledge_git import ApprovedGitRepositories, GitLimits


class AccountError(ValueError):
    pass


def _refresh_history_provider_revision(provider, value):
    """Return only an explicitly reported, display-safe provider revision label."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    if provider in {"local_git", "github", "gitlab"}:
        return value if re.fullmatch(r"[0-9a-fA-F]{40,64}", value) else None
    return None


def _safe_receipt_path(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or value.startswith("/")
        or "\\" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(
            marker in value.lower()
            for marker in (".env", "secret", "credentials", "private_key", "token")
        )
    ):
        return None
    return value


def _changed_path_receipt(rows):
    """Return bounded, sanitized source paths and truthful reported totals."""
    statuses = {"added", "modified", "renamed", "removed", "changed", "excluded"}
    total = len(rows)
    result = []
    for row in rows[:50]:
        if not isinstance(row, dict):
            continue
        path = _safe_receipt_path(row.get("path"))
        raw_status = row.get("status")
        metadata = row.get("metadata")
        status = raw_status
        if row.get("deleted") is True:
            status = "excluded" if isinstance(metadata, dict) and "excluded" in metadata else "removed"
        if path is None or status not in statuses:
            continue
        item = {"path": path, "status": status}
        previous_path = _safe_receipt_path(row.get("previous_path"))
        if status == "renamed" and previous_path is not None:
            item["previous_path"] = previous_path
        result.append(item)
    return {
        "changed_paths": result,
        "changed_paths_total": total,
        "changed_paths_truncated": total > len(result),
    }


def _decode_refresh_failure(value):
    prefix = "refresh-failure-v1:"
    if not isinstance(value, str) or not value.startswith(prefix):
        return None
    try:
        row = json.loads(value[len(prefix) :])
    except (TypeError, ValueError):
        return None
    reasons = {
        "document_limit",
        "document_parse_failed",
        "invalid_document",
        "invalid_text_encoding",
        "parser_failed",
        "parser_timeout",
        "parser_unavailable",
        "unsupported_format",
    }
    if (
        not isinstance(row, dict)
        or row.get("version") != 1
        or not isinstance(row.get("attempt_id"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", row["attempt_id"])
        or row.get("stage") != "document_parsing"
        or row.get("reason_code") not in reasons
        or not isinstance(row.get("created_at"), (str, int, float))
    ):
        return None
    output = {
        "version": 1,
        "attempt_id": row["attempt_id"],
        "stage": "document_parsing",
        "reason_code": row["reason_code"],
        "created_at": row["created_at"],
    }
    path = _safe_receipt_path(row.get("path"))
    if path is not None:
        output["path"] = path
    document_id = row.get("document_id")
    if isinstance(document_id, str) and 1 <= len(document_id) <= 128 and not any(
        ord(char) < 32 or ord(char) == 127 for char in document_id
    ):
        output["document_id"] = document_id
    return output


class RepositoryScopeChanged(AccountError):
    """A reviewed Git repository selection no longer names current scope."""


def _provider_environment(profile_dir=None):
    # Provider CLIs receive transport/locale settings, never engine credentials
    # or an unrelated provider's default account configuration.
    allowed = {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
    env = {key: value for key, value in os.environ.items() if key in allowed}
    if profile_dir is not None:
        env["HOME"] = str(profile_dir)
    return env


def _cloud_selection_id(owner, account_id, provider, kind, item_identity):
    value = "\x1f".join((owner, account_id, provider, kind, item_identity))
    return "sel:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _scope_public_metadata(payload):
    """Expose only reviewed repository identity fields beside opaque IDs."""
    keys = (
        "host",
        "repository",
        "repository_url",
        "is_fork",
        "upstream",
        "default_branch",
        "ref",
        "revision_id",
        "is_default",
    )
    result = {key: payload[key] for key in keys if key in payload and payload[key] is not None}
    complete = all(
        isinstance(payload.get(key), str) and bool(payload[key])
        for key in ("host", "repository", "default_branch")
    )
    if "ref" in payload:
        complete = complete and isinstance(payload.get("revision_id"), str) and bool(
            re.fullmatch(r"[0-9a-f]{40,64}", payload["revision_id"])
        )
    if payload.get("scope_review_version") == 1 and complete:
        result["scope_review_available"] = True
    return result


def _cloud_preview_metadata(item):
    """Return bounded provider metadata for a no-fetch eligibility preview."""
    import re

    mime = item.get("mime_type", item.get("mimeType"))
    if isinstance(mime, str):
        mime = mime.split(";", 1)[0].strip().lower()
        if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", mime):
            mime = None
    else:
        mime = None
    size = item.get("size", item.get("size_bytes"))
    if isinstance(size, str) and size.isascii() and size.isdigit() and len(size) <= 16:
        size = int(size)
    if type(size) is not int or not 0 <= size <= 9_007_199_254_740_991:
        size = None
    return {"mime_type": mime, "size_bytes": size}


def _validate_no_inline_credentials(value):
    forbidden = {
        "token",
        "access_token",
        "refresh_token",
        "client_secret",
        "oauth_token",
        "password",
        "secret",
    }
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in forbidden:
                raise AccountError(
                    "source account config may contain credential references, not credentials"
                )
            _validate_no_inline_credentials(child)
    elif isinstance(value, list):
        for child in value:
            _validate_no_inline_credentials(child)


class FileCredentialVault:
    """Small local vault for OAuth tokens, protected by owner-bound 0600 storage."""

    def __init__(self, path):
        self.path = Path(path).expanduser().absolute()

    def _ensure_parent(self):
        import stat

        created = not self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.is_symlink() or not self.path.parent.is_dir():
            raise AccountError("credential vault directory is invalid")
        if os.name == "posix":
            mode = stat.S_IMODE(self.path.parent.stat().st_mode)
            if self.path.parent.stat().st_uid != os.geteuid():
                raise AccountError("credential vault directory owner mismatch")
            if created:
                os.chmod(self.path.parent, 0o700)
            elif mode & 0o077:
                raise AccountError("credential vault directory must be private")

    def _load(self, create=False):
        import stat

        if not self.path.parent.exists():
            if create:
                self._ensure_parent()
            else:
                return {}
        else:
            self._ensure_parent()
        if not self.path.exists():
            if not create:
                return {}
            return {}
        if self.path.is_symlink() or not self.path.is_file():
            raise AccountError("credential vault must be a regular file")
        info = self.path.stat()
        if os.name == "posix" and (
            stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()
        ):
            raise AccountError("credential vault must be owner-owned mode 0600")
        try:
            with self.path.open("r", encoding="utf-8") as source:
                data = json.load(source)
        except (OSError, json.JSONDecodeError):
            raise AccountError("credential vault could not be read") from None
        if not isinstance(data, dict):
            raise AccountError("credential vault has invalid format")
        return data

    def _save(self, data):
        import tempfile

        self._ensure_parent()
        fd, name = tempfile.mkstemp(prefix=".credentials-", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(data, target, separators=(",", ":"))
                target.flush()
                os.fsync(target.fileno())
            os.replace(name, self.path)
            os.chmod(self.path, 0o600)
            dirfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except Exception:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise

    def _locked(self):
        import fcntl
        from contextlib import contextmanager

        @contextmanager
        def hold():
            self._ensure_parent()
            lock_path = self.path.parent / ".credentials.lock"
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        return hold()

    def store(self, principal, token, metadata=None):
        owner = KnowledgeAccounts.owner_key(principal)
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 8192
            or "\n" in token
        ):
            raise AccountError("invalid provider credential")
        with self._locked():
            data = self._load(create=True)
            ref = "vault:" + __import__("uuid").uuid4().hex
            data[ref] = {
                "owner_key": owner,
                "token": token,
                "provider": (metadata or {}).get("provider"),
                "created_at": time.time(),
            }
            self._save(data)
        return ref

    def resolve(self, ref, principal):
        row = self._load().get(ref)
        if not row or row.get("owner_key") != KnowledgeAccounts.owner_key(principal):
            return None
        return row.get("token")

    def delete(self, ref, principal):
        with self._locked():
            data = self._load()
            row = data.get(ref)
            if row and row.get("owner_key") == KnowledgeAccounts.owner_key(principal):
                del data[ref]
                self._save(data)


@dataclass(frozen=True)
class ProviderProfile:
    """Operator-created attachment; credential_ref is an opaque vault key."""

    profile_id: str
    provider: str
    owner: str
    external_account_id: str
    credential_ref: str | None = None
    config_path: str | None = None
    remote: str | None = None
    repository_alias: str | None = None
    scopes: tuple[str, ...] = ()
    authorization_method: str = "operator-attached"
    state: str = "connected"


class KnowledgeAccounts:
    """Bound profiles to their owner and fetch selected provider source revisions.

    `profiles` and `secret_resolver` are server-side dependencies. They must not
    be populated from request-supplied filesystem paths or browser tokens.
    """

    PROVIDERS: ClassVar[frozenset[str]] = frozenset(
        {"google_drive", "onedrive", "github", "gitlab", "local_git", "rclone"}
    )

    def __init__(
        self,
        profiles: Mapping[str, ProviderProfile],
        *,
        secret_resolver: Callable,
        git_aliases: Mapping[str, str] | None = None,
        limits=None,
    ):
        self.profiles = dict(profiles)
        self.secret_resolver = secret_resolver
        self.git = ApprovedGitRepositories(
            git_aliases or {}, limits=limits or GitLimits()
        )
        for key, profile in self.profiles.items():
            if (
                key != profile.profile_id
                or profile.provider not in self.PROVIDERS
                or not profile.owner
            ):
                raise AccountError("invalid server-side provider profile")

    @staticmethod
    def owner_key(principal):
        agent = getattr(principal, "agent", None)
        deployment = getattr(principal, "deployment", None)
        workspace = getattr(principal, "workspace", None)
        if not agent or not deployment or not workspace:
            raise AccountError("authenticated workspace principal required")
        return f"{workspace}\x1f{agent}\x1f{deployment}"

    def accounts(self, principal):
        owner = self.owner_key(principal)
        return [
            {
                "profile_id": p.profile_id,
                "provider": p.provider,
                "account": p.external_account_id,
                "state": p.state,
                "authorization_method": p.authorization_method,
                "scopes": list(p.scopes),
                "setup_required": p.state in {"setup_required", "reauth_required"},
            }
            for p in self.profiles.values()
            if p.owner == owner
        ]

    def fetch(
        self,
        principal,
        profile_id,
        selection,
        *,
        indexed_revision=None,
        event_truncated=False,
        path_identities=None,
    ):
        """Fetch selected bytes only; caller atomically passes results to source_sync."""
        owner = self.owner_key(principal)
        profile = self.profiles.get(profile_id)
        if not profile or profile.owner != owner:
            raise AccountError("provider profile unavailable")
        if profile.state != "connected":
            raise AccountError("provider account requires setup or reauthorization")
        selection = selection or {}
        grants = [
            {
                "agent": principal.agent,
                "deployment": principal.deployment,
                "workspace": principal.workspace,
            }
        ]
        if profile.provider == "local_git":
            if not profile.repository_alias:
                raise AccountError("approved repository alias unavailable")
            snap = self.git.refresh(
                profile.repository_alias,
                selection.get("ref", "HEAD"),
                indexed_commit=indexed_revision,
                event_commit=selection.get("event_commit"),
                event_truncated=event_truncated,
                acl_grants=grants,
                path_identities=path_identities,
            )
            result = {
                "records": list(snap.files),
                "revision": snap.target_commit,
                "changes": [c.__dict__ for c in snap.changes],
                "partial": False,
                "complete": snap.reconciled,
                "reconciled": snap.reconciled,
                "truncated_hint": snap.truncated_hint,
                "skipped_items": snap.skipped_items,
                "withdrawn_skipped_items": snap.withdrawn_skipped_items,
                "skipped_item_details": list(snap.skipped_item_details),
                "skipped_item_details_truncated": snap.skipped_items
                > len(snap.skipped_item_details),
            }
            if indexed_revision is not None:
                result.update(
                    _changed_path_receipt(
                        [
                            {
                                "path": change.path,
                                "previous_path": change.previous_path,
                                "status": {
                                    "A": "added",
                                    "M": "modified",
                                    "R": "renamed",
                                    "D": "removed",
                                    "T": "changed",
                                }.get(change.status),
                            }
                            for change in snap.changes
                        ]
                    )
                )
            return result
        if profile.provider == "rclone":
            if not profile.config_path or not profile.remote:
                raise AccountError("authorized rclone remote setup required")
            adapter = RcloneDocumentConnector(
                profile.config_path, profile.remote, principal=grants[0]
            )
            result = adapter.sync(selection.get("path", ""))
            result["complete"] = True
            return result
        if (
            profile.provider == "onedrive"
            and profile.authorization_method == "onedrive-cli-oauth"
        ):
            import shutil

            if not shutil.which(rclone_executable()):
                raise AccountError("The server rclone CLI is unavailable.")
            if not profile.config_path or not profile.remote:
                raise AccountError("OneDrive authorization profile unavailable")
            adapter = RcloneDocumentConnector(
                profile.config_path, profile.remote, principal=grants[0]
            )
            result = adapter.sync(
                selection.get("path", ""),
                selected_kind=selection.get("kind", "folder"),
            )
            result["complete"] = True
            return result
        if (
            profile.provider == "google_drive"
            and profile.authorization_method == "google-drive-cli-oauth"
        ):
            import shutil

            if not shutil.which(rclone_executable()):
                raise AccountError("The server rclone CLI is unavailable.")
            if not profile.config_path or not profile.remote:
                raise AccountError("Google Drive authorization profile unavailable")
            adapter = RcloneDocumentConnector(
                profile.config_path, profile.remote, principal=grants[0]
            )
            result = adapter.sync(
                selection.get("path", ""),
                selected_kind=selection.get("kind", "folder"),
            )
            result["complete"] = True
            return result
        if not profile.credential_ref:
            raise AccountError("provider credential reference unavailable")
        token = self.secret_resolver(profile.credential_ref, principal)
        if not isinstance(token, str) or not token:
            raise AccountError("provider account requires reauthorization")
        client = {
            "google_drive": GoogleDriveClient,
            "onedrive": OneDriveClient,
            "github": GitHubClient,
            "gitlab": GitLabClient,
        }.get(profile.provider)
        if client is None:
            raise AccountError("unsupported provider")
        api = client(token, principal=grants[0])
        if profile.provider == "google_drive":
            return {
                "records": api.sync(
                    file_ids=selection.get("file_ids"),
                    folder_ids=selection.get("folder_ids"),
                ),
                "revision": "selected-current",
                "partial": False,
                "complete": True,
            }
        if profile.provider == "onedrive":
            if profile.authorization_method == "microsoft-device-code":
                return api.sync_selected(
                    file_ids=selection.get(
                        "selected_ids", selection.get("file_ids", [])
                    ),
                    folder_ids=selection.get("folder_ids", []),
                )
            return api.sync(
                selected_ids=selection.get(
                    "selected_ids", selection.get("file_ids", [])
                ),
                delta_url=selection.get(
                    "delta_url", "https://graph.microsoft.com/v1.0/me/drive/root/delta"
                ),
                delta_token=selection.get("delta_token"),
            )
        if profile.provider == "github":
            if not all(selection.get(k) for k in ("owner", "repo", "ref")):
                raise AccountError("select GitHub repository and branch")
            out = api.repository(
                selection["owner"],
                selection["repo"],
                ref=selection["ref"],
                indexed_commit=indexed_revision,
                event_truncated=event_truncated,
                path_identities=path_identities,
            )
            result = {
                "records": out["files"],
                "revision": out["target_commit"],
                "partial": False,
                "complete": out["complete"],
                "reconciled": out["reconciled"],
                "skipped_items": out.get("skipped_items", 0),
                "withdrawn_skipped_items": out.get("withdrawn_skipped_items", 0),
                "skipped_item_details": out.get("skipped_item_details", []),
                "skipped_item_details_truncated": out.get(
                    "skipped_item_details_truncated", False
                ),
            }
            if indexed_revision is not None:
                result.update(_changed_path_receipt(out["files"]))
            return result
        if not selection.get("project") or not selection.get("ref"):
            raise AccountError("select GitLab project and branch")
        out = api.repository(
            selection["project"],
            ref=selection["ref"],
            indexed_commit=indexed_revision,
            event_truncated=event_truncated,
            path_identities=path_identities,
        )
        result = {
            "records": out["files"],
            "revision": out["target_commit"],
            "partial": False,
            "complete": out["complete"],
            "reconciled": out["reconciled"],
            "skipped_items": out.get("skipped_items", 0),
            "withdrawn_skipped_items": out.get("withdrawn_skipped_items", 0),
            "skipped_item_details": out.get("skipped_item_details", []),
            "skipped_item_details_truncated": out.get(
                "skipped_item_details_truncated", False
            ),
        }
        if indexed_revision is not None:
            result.update(_changed_path_receipt(out["files"]))
        return result


class GitHubDeviceLogin:
    """Start/poll official `gh auth login --web` in a server-owned per-user profile.

    The only data exposed by `poll` is GitHub's device verification URL and
    one-time user code. Access tokens are read privately from gh after completion
    and passed directly to the injected credential vault callback.
    """

    CODE_RE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b")
    URL_RE = re.compile(r"https://github\.com/login/device")

    def __init__(
        self,
        profile_root,
        *,
        gh_executable="gh",
        vault_store: Callable,
        on_connected: Callable | None = None,
        vault_delete: Callable | None = None,
        popen_factory=None,
        run_factory=None,
        timeout=600,
    ):
        self.root = Path(profile_root).resolve()
        self.gh = gh_executable
        self.vault_store = vault_store
        self.on_connected = on_connected
        self.vault_delete = vault_delete
        self.popen_factory = popen_factory or subprocess.Popen
        self.run_factory = run_factory or subprocess.run
        self.timeout = timeout
        self.jobs = {}

    def begin(self, principal):
        key = KnowledgeAccounts.owner_key(principal)
        profile_dir = self.root / hashlib.sha256(key.encode()).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        if profile_dir.is_symlink():
            raise AccountError("invalid GitHub CLI profile directory")
        os.chmod(profile_dir, 0o700)
        existing = self.jobs.get(key)
        if existing and existing["process"].poll() is None:
            raise AccountError("GitHub authorization is already pending")
        env = _provider_environment(profile_dir)
        env.update(
            {
                "GH_CONFIG_DIR": str(profile_dir),
                "GH_PROMPT_DISABLED": "1",
                "GH_NO_UPDATE_NOTIFIER": "1",
                "GH_TELEMETRY": "false",
                "GH_BROWSER": "/bin/true",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        try:
            from palimpsest.domains.operations.owned_process import spawn_owned_command

            proc = spawn_owned_command(
                [
                    self.gh,
                    "auth",
                    "login",
                    "--web",
                    "--hostname",
                    "github.com",
                    "--git-protocol",
                    "https",
                    "--skip-ssh-key",
                    "--scopes",
                    "repo",
                    "--insecure-storage",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                timeout=self.timeout,
                popen_factory=self.popen_factory,
            )
        except OSError:
            raise AccountError("GitHub CLI is unavailable") from None
        self.jobs[key] = {
            "process": proc,
            "profile_dir": str(profile_dir),
            "env": env,
            "started": time.monotonic(),
            "output": bytearray(),
            "principal": principal,
        }
        self.jobs[key]["authorization_id"] = __import__("uuid").uuid4().hex
        authorization_id = self.jobs[key]["authorization_id"]
        result = self.poll(principal, authorization_id)
        result.setdefault("authorization_id", authorization_id)
        return result

    def poll(self, principal, authorization_id=None):
        key = KnowledgeAccounts.owner_key(principal)
        job = self.jobs.get(key)
        if not job:
            return {"state": "not_started"}
        if not authorization_id or job.get("authorization_id") != authorization_id:
            raise AccountError("provider authorization unavailable")
        proc = job["process"]
        elapsed = time.monotonic() - job["started"]
        remaining_ms = max(0, int((self.timeout - elapsed) * 1000))
        if elapsed > self.timeout:
            self._stop(job)
            self.jobs.pop(key, None)
            self._cleanup_profile(job)
            return {"state": "expired"}
        self._drain(job)
        status = proc.poll()
        if status is None:
            text = job["output"].decode("utf-8", "replace")
            code = self.CODE_RE.search(text)
            url = self.URL_RE.search(text)
            result = {
                "state": "pending",
                "authorization_expires_in_ms": remaining_ms,
                "scopes": ["repo"],
                "scope_warning": "GitHub OAuth repo scope includes write access; review the connected CLI account permissions.",
            }
            if code and url:
                result.update(
                    {"verification_uri": url.group(0), "user_code": code.group(0)}
                )
            return result
        if status:
            self.jobs.pop(key, None)
            if proc.stdout:
                proc.stdout.close()
            self._cleanup_profile(job)
            return {"state": "failed", "reason": "GitHub CLI authorization failed"}
        # gh's stored token never leaves this method except through the vault.
        ref = None
        try:
            token = (
                self.run_factory(
                    [self.gh, "auth", "token", "--hostname", "github.com"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=10,
                    env=job["env"],
                    check=True,
                )
                .stdout.decode()
                .strip()
            )
            if not token or len(token) > 8192 or "\n" in token:
                raise ValueError
            ref = self.vault_store(
                principal,
                token,
                {
                    "provider": "github",
                    "scopes": ["repo"],
                    "method": "github-cli-device",
                },
            )
            if not isinstance(ref, str) or not ref:
                raise ValueError
            if self.on_connected:
                self.on_connected(
                    principal,
                    ref,
                    {
                        "provider": "github",
                        "scopes": ["repo"],
                        "method": "github-cli-device",
                        "profile_dir": job["profile_dir"],
                    },
                )
        except Exception:
            if ref and self.vault_delete:
                try:
                    self.vault_delete(ref, principal)
                except Exception:
                    pass
            self.jobs.pop(key, None)
            if proc.stdout:
                proc.stdout.close()
            self._cleanup_profile(job)
            return {
                "state": "failed",
                "reason": "GitHub credential could not be stored securely",
            }
        self.jobs.pop(key, None)
        if proc.stdout:
            proc.stdout.close()
        self._cleanup_profile(job)
        return {
            "state": "connected",
            "authorization_id": authorization_id,
            "account_id": "github:" + hashlib.sha256(key.encode()).hexdigest()[:24],
            "authorization_method": "github-cli-device",
            "scopes": ["repo"],
            "scope_warning": "GitHub OAuth repo scope includes write access; review the connected CLI account permissions.",
        }

    def _drain(self, job):
        proc = job["process"]
        if not proc.stdout:
            return
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        try:
            while len(job["output"]) < 8192:
                block = os.read(fd, min(1024, 8192 - len(job["output"])))
                if not block:
                    break
                job["output"].extend(block)
        except BlockingIOError:
            pass

    @staticmethod
    def _stop(job):
        proc = job["process"]
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
        if proc.stdout:
            proc.stdout.close()

    @staticmethod
    def _cleanup_profile(job):
        import shutil

        shutil.rmtree(job["profile_dir"], ignore_errors=True)


class GitLabDeviceLogin:
    """Run glab's device flow in a private, persistent per-owner config."""

    SCOPES: ClassVar[tuple[str, ...]] = (
        "openid",
        "profile",
        "read_user",
        "write_repository",
        "api",
    )
    WARNING = (
        "GitLab glab requests write_repository and api scopes. These grant repository "
        "write and broad API access; Palimpsest itself uses read-only GitLab requests. "
        "Review and approve these permissions on GitLab only if they are acceptable."
    )
    CODE_RE = re.compile(r"\b[A-Z0-9]{4,8}(?:-[A-Z0-9]{4})?\b")

    def __init__(
        self,
        profile_root,
        *,
        executable="glab",
        on_connected=None,
        popen_factory=None,
        run_factory=None,
        timeout=600,
        device_supported=None,
    ):
        self.root = Path(profile_root).resolve()
        self.executable = executable
        self.on_connected = on_connected
        self.popen_factory = popen_factory or subprocess.Popen
        self.run_factory = run_factory or subprocess.run
        self.timeout = timeout
        self.jobs = {}
        self._owner_locks = weakref.WeakValueDictionary()
        self._owner_locks_guard = threading.Lock()
        self._device_supported = device_supported

    def _owner_lock(self, key):
        with self._owner_locks_guard:
            lock = self._owner_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._owner_locks[key] = lock
            return lock

    def supports_device(self):
        if self._device_supported is not None:
            return bool(self._device_supported)
        try:
            import tempfile

            with tempfile.TemporaryDirectory(
                prefix="palimpsest-glab-capability-"
            ) as home:
                os.chmod(home, 0o700)
                result = self.run_factory(
                    [self.executable, "auth", "login", "--help"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    timeout=5,
                    check=True,
                    env=self._clean_env(home),
                    cwd=home,
                )
            help_text = result.stdout.decode("utf-8", "replace")
            self._device_supported = "--device" in help_text
        except Exception:
            self._device_supported = False
        return self._device_supported

    @staticmethod
    def _clean_env(profile_dir):
        env = _provider_environment(profile_dir)
        env.update(
            {
                "GITLAB_HOST": "gitlab.com",
                "GIT_TERMINAL_PROMPT": "0",
                "GLAB_SEND_TELEMETRY": "false",
                "GLAB_CHECK_UPDATE": "false",
                "TERM": "dumb",
                "NO_COLOR": "1",
            }
        )
        if profile_dir:
            env["GLAB_CONFIG_DIR"] = str(profile_dir)
        return env

    def begin(self, principal):
        if not self.supports_device():
            raise AccountError("Installed glab does not support device authorization")
        key = KnowledgeAccounts.owner_key(principal)
        with self._owner_lock(key):
            existing = self.jobs.get(key)
            if existing and existing["process"].poll() is None:
                raise AccountError("GitLab authorization is already pending")
            if existing:
                if existing["process"].stdout:
                    existing["process"].stdout.close()
                self._cleanup(existing)
                self.jobs.pop(key, None)
            profile_dir = (
                self.root
                / hashlib.sha256(key.encode()).hexdigest()
                / __import__("uuid").uuid4().hex
            )
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.root.is_symlink() or not self.root.is_dir():
                raise AccountError("invalid GitLab CLI profile root")
            os.chmod(self.root, 0o700)
            profile_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
            os.chmod(profile_dir.parent, 0o700)
            os.chmod(profile_dir, 0o700)
            env = self._clean_env(profile_dir)
            try:
                from palimpsest.domains.operations.owned_process import spawn_owned_command

                proc = spawn_owned_command(
                    [
                        self.executable,
                        "auth",
                        "login",
                        "--hostname",
                        "gitlab.com",
                        "--device",
                        "--insecure-storage",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=env,
                    cwd=profile_dir,
                    timeout=self.timeout,
                    popen_factory=self.popen_factory,
                )
            except OSError:
                import shutil

                shutil.rmtree(profile_dir, ignore_errors=True)
                raise AccountError("GitLab CLI is unavailable") from None
            job = {
                "process": proc,
                "profile_dir": str(profile_dir),
                "env": env,
                "started": time.monotonic(),
                "output": bytearray(),
                "principal": principal,
                "authorization_id": "gitlab:" + __import__("uuid").uuid4().hex,
            }
            self.jobs[key] = job
            authorization_id = job["authorization_id"]
        return self.poll(principal, authorization_id)

    def poll(self, principal, authorization_id=None):
        key = KnowledgeAccounts.owner_key(principal)
        with self._owner_lock(key):
            return self._poll_locked(principal, authorization_id)

    def _poll_locked(self, principal, authorization_id=None):
        key = KnowledgeAccounts.owner_key(principal)
        job = self.jobs.get(key)
        if not job:
            return {"state": "not_started"}
        if not authorization_id or authorization_id != job["authorization_id"]:
            raise AccountError("provider authorization unavailable")
        proc = job["process"]
        elapsed = time.monotonic() - job["started"]
        remaining_ms = max(0, int((self.timeout - elapsed) * 1000))
        if elapsed > self.timeout:
            self._stop(job)
            self.jobs.pop(key, None)
            self._cleanup(job)
            return {"state": "expired"}
        self._drain(job)
        status = proc.poll()
        if status is None:
            output = job["output"].decode("utf-8", "replace")
            code = self.CODE_RE.search(output)
            url = re.search(r"https://gitlab\.com/oauth/device\b", output)
            result = {
                "state": "pending",
                "authorization_id": authorization_id,
                "provider": "gitlab",
                "authorization_expires_in_ms": remaining_ms,
                "scopes": list(self.SCOPES),
                "scope_warning": self.WARNING,
            }
            if code and url:
                result.update(
                    {"verification_uri": url.group(0), "user_code": code.group(0)}
                )
            return result
        if status:
            self.jobs.pop(key, None)
            if proc.stdout:
                proc.stdout.close()
            self._cleanup(job)
            return {"state": "failed", "reason": "GitLab CLI authorization failed"}
        profile_id = Path(job["profile_dir"]).name
        ref = "glab:" + profile_id
        try:
            if self.on_connected:
                self.on_connected(
                    principal,
                    ref,
                    {
                        "provider": "gitlab",
                        "scopes": list(self.SCOPES),
                        "method": "gitlab-cli-device",
                        "profile_dir": job["profile_dir"],
                    },
                )
        except Exception:
            self.jobs.pop(key, None)
            self._cleanup(job)
            return {"state": "failed", "reason": "GitLab account could not be stored"}
        self.jobs.pop(key, None)
        if proc.stdout:
            proc.stdout.close()
        return {
            "state": "connected",
            "authorization_id": authorization_id,
            "provider": "gitlab",
            "account_id": "gitlab:" + hashlib.sha256(key.encode()).hexdigest()[:24],
            "authorization_method": "gitlab-cli-device",
            "scopes": list(self.SCOPES),
            "scope_warning": self.WARNING,
        }

    def resolve_token(self, ref, principal):
        KnowledgeAccounts.owner_key(principal)
        if not isinstance(ref, str) or not re.fullmatch(r"glab:[0-9a-f]{32}", ref):
            return None
        profile_dir = self.profile_path(ref, principal)
        try:
            info = profile_dir.lstat()
            import stat

            if (
                profile_dir.is_symlink()
                or not profile_dir.is_dir()
                or (
                    os.name == "posix"
                    and (
                        info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o700
                    )
                )
            ):
                return None
        except OSError:
            return None
        env = self._clean_env(profile_dir)
        try:
            # This authenticated read makes glab refresh its OAuth token first.
            self.run_factory(
                [self.executable, "api", "user"],
                cwd=profile_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
            result = self.run_factory(
                [
                    self.executable,
                    "auth",
                    "status",
                    "--hostname",
                    "gitlab.com",
                    "--show-token",
                ],
                cwd=profile_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=10,
                check=True,
            )
            # glab's human-readable auth status, including --show-token, is
            # written to stderr as "Token found in <source>: <token>".
            status_text = result.stderr.decode("utf-8", "replace")
            match = re.search(
                r"(?im)^\s*(?:✓\s+)?Token found in [^:\r\n]+:\s*(\S+)\s*$",
                status_text,
            )
            token = match.group(1) if match else ""
            if (
                not token
                or len(token) > 8192
                or any(ord(c) < 33 or ord(c) > 126 for c in token)
            ):
                return None
            return token
        except Exception:
            return None

    def profile_path(self, ref, principal):
        if not isinstance(ref, str) or not re.fullmatch(r"glab:[0-9a-f]{32}", ref):
            return None
        key = KnowledgeAccounts.owner_key(principal)
        return self.root / hashlib.sha256(key.encode()).hexdigest() / ref[5:]

    @staticmethod
    def _drain(job):
        proc = job["process"]
        if not proc.stdout:
            return
        os.set_blocking(proc.stdout.fileno(), False)
        try:
            while len(job["output"]) < 8192:
                block = os.read(
                    proc.stdout.fileno(), min(1024, 8192 - len(job["output"]))
                )
                if not block:
                    break
                job["output"].extend(block)
        except BlockingIOError:
            pass

    @staticmethod
    def _stop(job):
        proc = job["process"]
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
        if proc.stdout:
            proc.stdout.close()

    @staticmethod
    def _cleanup(job):
        import shutil

        shutil.rmtree(job["profile_dir"], ignore_errors=True)


class SourceAccounts:
    """Viewer-bound integration facade over configured accounts and source sync.

    Configuration is supplied by an operator-owned JSON file. The constructor
    performs no database writes; source_account_* binding schema is initialized
    only by explicit attach/refresh actions.
    """

    def __init__(
        self,
        store,
        knowledge,
        config_path=None,
        *,
        credential_resolver=None,
        github_login=None,
        clock=None,
    ):
        self.store = store
        self.knowledge = knowledge
        configured_path = config_path or os.environ.get(
            "PALIMPSEST_SOURCE_ACCOUNTS_CONFIG"
        )
        store_path = getattr(self.store, "_path", None)
        fallback_root = (
            Path(store_path).parent
            if store_path
            else Path(configured_path).expanduser().absolute().parent
            if configured_path
            else Path.cwd()
        )
        self.data_root = (
            Path(
                os.environ.get(
                    "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR",
                    fallback_root / "source-accounts",
                )
            )
            .expanduser()
            .absolute()
        )
        self.config_path = (
            Path(configured_path).expanduser().absolute()
            if configured_path
            else Path(
                os.environ.get("PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR", self.data_root)
            )
            / "accounts.json"
        )
        vault_path = os.environ.get("PALIMPSEST_SOURCE_ACCOUNTS_VAULT") or (
            self.data_root / "vault" / "credentials.json"
        )
        self.vault = FileCredentialVault(vault_path)
        from .google_source_oauth import GoogleSourceOAuth

        self.google_login = GoogleSourceOAuth(
            self.data_root,
            self.vault,
            self._store_google_account,
            identity_lookup=self._lookup_google_identity,
        )
        from .microsoft_source_oauth import MicrosoftSourceOAuth

        self.microsoft_login = MicrosoftSourceOAuth(
            self.data_root, self.vault, self._store_microsoft_account
        )
        base_resolver = credential_resolver or self.vault.resolve

        def resolve_credential(ref, principal):
            if isinstance(ref, str) and ref.startswith("glab:"):
                return (
                    self.gitlab_login.resolve_token(ref, principal)
                    if self.gitlab_login
                    else None
                )
            raw = base_resolver(ref, principal)
            if raw is None and credential_resolver is not None:
                candidate = self.vault.resolve(ref, principal)
                if isinstance(candidate, str):
                    try:
                        candidate_value = json.loads(candidate)
                    except json.JSONDecodeError:
                        candidate_value = None
                    if isinstance(candidate_value, dict) and candidate_value.get(
                        "kind"
                    ) in {"google-oauth2-token", "microsoft-oauth2-token"}:
                        raw = candidate
            if isinstance(raw, str):
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError:
                    value = None
                if (
                    isinstance(value, dict)
                    and value.get("kind") == "google-oauth2-token"
                ):
                    return self.google_login.resolve_access_token(ref, principal)
                if (
                    isinstance(value, dict)
                    and value.get("kind") == "microsoft-oauth2-token"
                ):
                    return self.microsoft_login.resolve_access_token(ref, principal)
            return raw

        self.credential_resolver = resolve_credential
        self.github_login = github_login
        self.gitlab_login = None
        import shutil

        glab = shutil.which(os.environ.get("PALIMPSEST_GLAB_EXECUTABLE") or "glab")
        if glab:
            self.gitlab_login = GitLabDeviceLogin(
                self.data_root / "gitlab-profiles",
                executable=glab,
                on_connected=self._store_gitlab_account,
            )
        self._source_authorizations = {}
        self._source_authorization_lock = threading.Lock()
        self.clock = clock or (
            lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        )
        self.config = {"accounts": [], "repositories": {}}
        try:
            info = self.config_path.lstat()
        except FileNotFoundError:
            info = None
        if info is not None:
            if self.config_path.is_symlink():
                raise AccountError("source account config must not be a symlink")
            if not self.config_path.is_file():
                raise AccountError("source account config is not a regular file")
            if os.name == "posix" and (
                info.st_mode & 0o777 != 0o600 or info.st_uid != os.geteuid()
            ):
                raise AccountError(
                    "source account config must be owner-owned mode 0600"
                )
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise AccountError("source account config could not be read") from None
            if not isinstance(loaded, dict) or not isinstance(
                loaded.get("accounts", []), list
            ):
                raise AccountError("invalid source account config")
            _validate_no_inline_credentials(loaded)
            self.config = loaded
        if self.github_login is None:
            import shutil

            gh = shutil.which("gh")
            if gh:
                self.github_login = GitHubDeviceLogin(
                    self.data_root / "github-profiles",
                    gh_executable=gh,
                    vault_store=self.vault.store,
                    vault_delete=self.vault.delete,
                    on_connected=self._store_authorized_account,
                )
        elif (
            hasattr(self.github_login, "on_connected")
            and self.github_login.on_connected is None
        ):
            self.github_login.on_connected = self._store_authorized_account
            if (
                hasattr(self.github_login, "vault_delete")
                and self.github_login.vault_delete is None
            ):
                self.github_login.vault_delete = self.vault.delete
        profiles = {}
        for row in self.config.get("accounts", []):
            if not isinstance(row, dict):
                raise AccountError("invalid configured account")
            try:
                p = ProviderProfile(
                    profile_id=row["account_id"],
                    provider=row["provider"],
                    owner=row["owner_key"],
                    external_account_id=row.get(
                        "external_account_id", row["account_id"]
                    ),
                    credential_ref=row.get("credential_ref"),
                    config_path=row.get("config_path"),
                    remote=row.get("remote"),
                    repository_alias=row.get("repository_alias"),
                    scopes=tuple(row.get("scopes", [])),
                    authorization_method=row.get(
                        "authorization_method", "operator-attached"
                    ),
                    state=row.get("state", "connected"),
                )
            except (KeyError, TypeError):
                raise AccountError("invalid configured account") from None
            if p.profile_id in profiles:
                raise AccountError("duplicate provider account id in source config")
            profiles[p.profile_id] = p
        repo_aliases = self.config.get("repositories", {})
        if not isinstance(repo_aliases, dict):
            raise AccountError("invalid approved repository aliases")
        self.catalog = KnowledgeAccounts(
            profiles, secret_resolver=self.credential_resolver, git_aliases=repo_aliases
        )
        self.selections = {}
        for row in self.config.get("accounts", []):
            choices = row.get("selections", [])
            if not isinstance(choices, list) or len(choices) > 1000:
                raise AccountError("invalid account selections")
            self.selections[row["account_id"]] = {
                choice.get("selection_id"): choice
                for choice in choices
                if isinstance(choice, dict)
                and isinstance(choice.get("selection_id"), str)
            }

    @staticmethod
    def _owner(principal):
        return KnowledgeAccounts.owner_key(principal)

    def dispatch(self, operation, args, principal):
        args = args or {}
        if operation == "source_accounts":
            return self._accounts(principal)
        if operation == "source_authorize":
            return self._authorize(args, principal)
        if operation == "source_authorization":
            return self._authorization(args, principal)
        if operation == "source_attach":
            return self._attach(args, principal)
        if operation == "source_refresh":
            return self._refresh(args, principal)
        if operation == "source_browse":
            return self._browse(args, principal)
        raise AccountError("unsupported source account operation")

    def _accounts(self, principal):
        owner = self._owner(principal)
        configured = [
            a for a in self.config.get("accounts", []) if a.get("owner_key") == owner
        ]
        rows = []
        for a in configured:
            profile = self.catalog.profiles[a["account_id"]]
            state, reason = self._profile_status(profile, principal)
            rows.append(
                {
                    "account_id": a["account_id"],
                    "provider": a["provider"],
                    "label": a.get(
                        "label", a.get("external_account_id", a["provider"])
                    ),
                    "identity": {"state": "unavailable", "label": None},
                    "state": state,
                    "reason": reason,
                    "authorization_method": a.get(
                        "authorization_method", "operator-attached"
                    ),
                    "access_token_expires_at": self._reported_access_token_expiry(
                        profile, principal
                    ),
                    "scopes": list(profile.scopes),
                    "capabilities": a.get("capabilities", {}),
                    "selections": [
                        {
                            "selection_id": s["selection_id"],
                            "label": s.get("label", s["selection_id"]),
                            "kind": s.get("kind", "document"),
                        }
                        for s in a.get("selections", [])
                        if isinstance(s, dict) and "selection_id" in s
                    ],
                }
            )
        bindings = []
        dynamic = []
        try:
            with self.store._connection() as db:
                bindings = [
                    dict(r)
                    for r in db.execute(
                        "SELECT b.binding_id,b.source_id,b.account_id,b.selection_id,b.provider,b.state,b.indexed_revision,b.last_attempt,b.last_success,b.last_error,b.share_with_workspace,b.selection_json,s.generation source_generation,s.state source_state FROM source_account_bindings b JOIN knowledge_sources s ON s.id=b.source_id WHERE b.owner_key=? ORDER BY b.created_at",
                        (owner,),
                    )
                ]
                from .source_refresh import refresh_status

                statuses = refresh_status(db, [row["source_id"] for row in bindings])
                for binding in bindings:
                    try:
                        selection_json = binding.pop("selection_json", "{}")
                        selection = json.loads(selection_json)
                    except (TypeError, json.JSONDecodeError):
                        selection_json = "{}"
                        selection = {}
                    if not isinstance(selection, dict):
                        selection = {}
                    try:
                        from .source_policy import unpack_selection

                        _, indexing_policy, full_reconciliation_required = unpack_selection(
                            selection_json
                        )
                    except ContractError:
                        indexing_policy = None
                        full_reconciliation_required = None
                    binding["selection_label"] = str(
                        selection.get("label") or binding["selection_id"]
                    )[:160]
                    binding["selection_kind"] = str(selection.get("kind") or "document")[:40]
                    binding["effective_policy"] = indexing_policy
                    binding["full_reconciliation_required"] = full_reconciliation_required
                    binding["capabilities"] = {
                        "can_update_access": binding["source_state"] == "active",
                        "can_update_policy": binding["source_state"] == "active"
                        and binding["state"] == "active"
                        and indexing_policy is not None
                        and getattr(principal, "role", "") in {"read-write", "admin"}
                        and not getattr(self.store, "read_only", False),
                        "can_edit_selection_scope": False,
                        "can_edit_exclusions": False,
                    }
                    last_failure = _decode_refresh_failure(binding.get("last_error"))
                    if last_failure is not None:
                        binding["last_refresh_failure"] = last_failure
                        binding["last_error"] = "source_parse_failed"
                    binding["refresh"] = statuses.get(binding["source_id"])
                    binding["generation"] = binding.pop("source_generation")
                    if binding["source_state"] != "active":
                        binding["state"] = binding["source_state"]
                dynamic = [
                    dict(r)
                    for r in db.execute(
                        "SELECT account_id,provider,label,external_account_id,state,method,scopes_json FROM source_account_profiles WHERE owner_key=? ORDER BY created_at",
                        (owner,),
                    )
                ]
                for account in dynamic:
                    choices = [
                        dict(r)
                        for r in db.execute(
                            "SELECT selection_id,label,kind,selection_json FROM source_account_selections WHERE owner_key=? AND account_id=? ORDER BY created_at",
                            (owner, account["account_id"]),
                        )
                    ]
                    account["selections"] = [
                        {
                            "selection_id": s["selection_id"],
                            "label": s["label"],
                            "kind": s["kind"],
                        }
                        for s in choices
                    ]
        except Exception:
            pass  # Schema is intentionally initialized only on an explicit write.
        by_account = {row["account_id"]: row for row in rows}
        for a in dynamic:
            profile = self._dynamic_profile(a["account_id"], owner)
            state, reason = self._profile_status(profile, principal)
            identity = (
                {"state": "verified", "label": a["label"]}
                if a["provider"] == "google_drive"
                and isinstance(a.get("external_account_id"), str)
                and a["external_account_id"]
                and isinstance(a.get("label"), str)
                and a["label"].strip()
                and a["label"].strip().casefold() != "google drive"
                and not a["account_id"].startswith("google_drive:unverified:")
                else {"state": "unavailable", "label": None}
            )
            by_account[a["account_id"]] = {
                "account_id": a["account_id"],
                "provider": a["provider"],
                "label": a["label"],
                "state": a["state"] if a["state"] != "connected" else state,
                "reason": reason,
                "authorization_method": a["method"],
                "access_token_expires_at": self._reported_access_token_expiry(
                    profile, principal
                ),
                "scopes": json.loads(a["scopes_json"]),
                "identity": identity,
                **(
                    {"scope_warning": GitLabDeviceLogin.WARNING}
                    if a["provider"] == "gitlab" and a["method"] == "gitlab-cli-device"
                    else {}
                ),
                "capabilities": {
                    "can_attach": bool(a["selections"]),
                    "can_browse": state == "connected"
                    and a["provider"]
                    in {"github", "gitlab", "onedrive", "google_drive"}
                    and not (
                        a["provider"] == "google_drive"
                        and identity["state"] != "verified"
                    ),
                    "can_disconnect": (
                        getattr(principal, "role", "") in {"read-write", "admin"}
                        and not getattr(self.store, "read_only", False)
                        and a["state"] != "disconnected"
                    ),
                },
                "selections": a["selections"],
            }
        rows = list(by_account.values())
        providers = []
        for provider in (
            "google_drive",
            "onedrive",
            "github",
            "gitlab",
            "local_git",
            "rclone",
        ):
            account = next(
                (
                    a
                    for a in rows
                    if a.get("provider") == provider
                    and a.get("state", "connected") == "connected"
                ),
                None,
            )
            configuration = (
                self.google_login.status(principal)
                if provider == "google_drive"
                else self.microsoft_login.status(principal)
                if provider == "onedrive"
                else None
            )
            if provider == "github":
                can_authorize = self.github_login is not None
            elif provider in {"onedrive", "google_drive"}:
                import shutil

                can_authorize = bool(configuration["configured"]) or bool(
                    shutil.which(rclone_executable())
                )
            elif provider == "gitlab":
                can_authorize = bool(
                    self.gitlab_login and self.gitlab_login.supports_device()
                )
            else:
                can_authorize = False
            if account:
                state = "connected"
                reason = None
                method = account.get("authorization_method", "operator-attached")
            elif provider == "github" and self.github_login is not None:
                state = "setup_required"
                reason = None
                method = "github-cli-device"
            elif provider == "onedrive":
                state = "setup_required"
                method = (
                    configuration["authorization_method"]
                    if configuration["configured"]
                    else "rclone-browser-helper"
                )
                reason = (
                    None
                    if can_authorize
                    else "Install the rclone CLI on the engine to connect OneDrive."
                )
            elif provider == "google_drive":
                state = "setup_required"
                reason = (
                    None
                    if can_authorize
                    else "Install the rclone CLI on the engine to connect Google Drive."
                )
                method = (
                    configuration["authorization_method"]
                    if configuration["configured"]
                    else "rclone-browser-helper"
                )
            elif provider == "gitlab":
                state = "setup_required"
                method = "gitlab-cli-device"
                reason = (
                    None
                    if can_authorize
                    else "Install a glab version supporting `glab auth login --device`; set PALIMPSEST_GLAB_EXECUTABLE when it is outside PATH."
                )
            elif provider == "local_git":
                state = "setup_required"
                reason = "An operator must approve a local repository alias."
                method = "approved-local-alias"
                can_authorize = False
            else:
                state = "setup_required"
                reason = "Attach a server-side authorized account profile."
                method = "operator-attached"
                can_authorize = False
            providers.append(
                {
                    "provider": provider,
                    "state": state,
                    "reason": reason,
                    **(
                        {
                            "scopes": list(GitLabDeviceLogin.SCOPES),
                            "scope_warning": GitLabDeviceLogin.WARNING,
                        }
                        if provider == "gitlab"
                        else {
                            "scopes": ["https://www.googleapis.com/auth/drive.readonly"]
                        }
                        if provider == "google_drive"
                        else {"scopes": ["Files.Read", "offline_access"]}
                        if provider == "onedrive"
                        else {}
                    ),
                    "authorization_method": method,
                    **(
                        {"configuration": configuration}
                        if provider in {"google_drive", "onedrive"}
                        else {}
                    ),
                    "capabilities": {
                        "can_authorize": can_authorize,
                        "can_configure": provider in {"google_drive", "onedrive"},
                        "can_attach": bool(account),
                        "can_browse": bool(
                            account
                            and account.get("provider")
                            in {"github", "gitlab", "onedrive", "google_drive"}
                        ),
                    },
                }
            )
        return {
            "accounts": rows,
            "bindings": bindings,
            "providers": providers,
            "workspace": principal.workspace,
        }

    def _reported_access_token_expiry(self, profile, principal):
        """Return only a stored access-token expiry; never refresh or infer one."""
        try:
            if profile.owner != self._owner(principal):
                return None
            if profile.authorization_method in {
                "google-oauth2-pkce",
                "microsoft-device-code",
            }:
                raw = self.vault.resolve(profile.credential_ref, principal)
                bundle = json.loads(raw) if isinstance(raw, str) else None
                expected_kind = (
                    "google-oauth2-token"
                    if profile.authorization_method == "google-oauth2-pkce"
                    else "microsoft-oauth2-token"
                )
                if not isinstance(bundle, dict) or bundle.get("kind") != expected_kind:
                    return None
                value = bundle.get("expires_at")
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return None
                if not math.isfinite(value):
                    return None
                timestamp = datetime.datetime.fromtimestamp(
                    value, tz=datetime.timezone.utc
                )
            elif profile.authorization_method in {
                "google-drive-cli-oauth",
                "onedrive-cli-oauth",
            } and profile.config_path and profile.remote:
                path = Path(profile.config_path)
                no_follow = getattr(os, "O_NOFOLLOW", None)
                if no_follow is None:
                    return None
                flags = (
                    os.O_RDONLY
                    | no_follow
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NONBLOCK", 0)
                )
                fd = os.open(path, flags)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        return None
                    if os.name == "posix" and (
                        info.st_mode & 0o077 or info.st_uid != os.geteuid()
                    ):
                        return None
                    if info.st_size > 1_048_576:
                        return None
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        contents = stream.read(1_048_577)
                    if len(contents) > 1_048_576:
                        return None
                finally:
                    os.close(fd)
                config = configparser.ConfigParser(interpolation=None)
                config.read_string(contents.decode("utf-8"))
                if not config.has_section(profile.remote):
                    return None
                raw_token = config.get(profile.remote, "token", fallback=None)
                token = json.loads(raw_token) if raw_token else None
                value = token.get("expiry") if isinstance(token, dict) else None
                if not isinstance(value, str) or len(value) > 64:
                    return None
                timestamp = datetime.datetime.fromisoformat(
                    value.replace("Z", "+00:00")
                )
                if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                    return None
                timestamp = timestamp.astimezone(datetime.timezone.utc)
            else:
                return None
            return timestamp.isoformat(timespec="seconds").replace("+00:00", "Z")
        except (
            OSError,
            ValueError,
            TypeError,
            OverflowError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            configparser.Error,
        ):
            return None

    def _profile_status(self, profile, principal):
        if profile.state != "connected":
            return (
                profile.state,
                "Provider account is disconnected or requires reauthorization.",
            )
        if profile.provider in {
            "onedrive",
            "google_drive",
        } and profile.authorization_method in {
            "onedrive-cli-oauth",
            "google-drive-cli-oauth",
        }:
            import shutil

            provider_name = (
                "OneDrive" if profile.provider == "onedrive" else "Google Drive"
            )
            if not shutil.which(rclone_executable()):
                return (
                    "setup_required",
                    "The server rclone CLI is unavailable.",
                )
            if not profile.config_path or not profile.remote:
                return (
                    "reauth_required",
                    f"{provider_name} authorization profile is unavailable.",
                )
            try:
                info = Path(profile.config_path).lstat()
                if (
                    Path(profile.config_path).is_symlink()
                    or not Path(profile.config_path).is_file()
                    or (
                        os.name == "posix"
                        and (info.st_mode & 0o077 or info.st_uid != os.geteuid())
                    )
                ):
                    raise OSError
            except OSError:
                return (
                    "reauth_required",
                    f"{provider_name} authorization profile is unavailable.",
                )
        elif profile.provider in {"google_drive", "onedrive", "github", "gitlab"}:
            if not profile.credential_ref:
                return (
                    "reauth_required",
                    "No server-side provider credential reference is configured.",
                )
            if (
                profile.provider == "gitlab"
                and profile.authorization_method == "gitlab-cli-device"
            ):
                try:
                    import stat

                    path = (
                        self.gitlab_login.profile_path(
                            profile.credential_ref, principal
                        )
                        if self.gitlab_login
                        else None
                    )
                    info = path.lstat() if path else None
                    token = bool(
                        path
                        and info
                        and path.is_dir()
                        and not path.is_symlink()
                        and (
                            os.name != "posix"
                            or (
                                info.st_uid == os.geteuid()
                                and stat.S_IMODE(info.st_mode) == 0o700
                            )
                        )
                    )
                except Exception:
                    token = False
            else:
                try:
                    token = self.credential_resolver(profile.credential_ref, principal)
                except Exception:
                    token = None
            if not token:
                return (
                    "reauth_required",
                    "Server-side provider credential is unavailable; reconnect this account.",
                )
        if profile.provider == "rclone":
            if (
                not profile.config_path
                or not profile.remote
                or not Path(profile.config_path).is_file()
            ):
                return (
                    "setup_required",
                    "An approved authorized rclone profile is unavailable.",
                )
        if (
            profile.provider == "local_git"
            and profile.repository_alias not in self.catalog.git.aliases
        ):
            return (
                "setup_required",
                "The approved local repository alias is unavailable.",
            )
        return "connected", None

    def _begin_rclone_authorization(self, provider, principal):
        import shlex
        import shutil
        import uuid

        executable = rclone_executable()
        if not shutil.which(executable):
            raise AccountError("rclone is unavailable for browser authorization")
        command_executable = shlex.quote(executable)
        owner = self._owner(principal)
        if provider == "google_drive":
            command = (
                f'{command_executable} authorize "drive" --drive-scope "drive.readonly"'
            )
            scopes = ["https://www.googleapis.com/auth/drive.readonly"]
        elif provider == "onedrive":
            command = (
                f'{command_executable} authorize "onedrive" '
                '--onedrive-access-scopes "Files.Read offline_access"'
            )
            scopes = ["Files.Read", "offline_access"]
        else:
            raise AccountError("unsupported rclone authorization provider")
        authorization_id = "auth:" + uuid.uuid4().hex
        now = time.monotonic()
        with self._source_authorization_lock:
            self._source_authorizations = {
                key: value
                for key, value in self._source_authorizations.items()
                if (
                    value["state"] == "exchanging"
                    or (
                        (value["owner"] != owner or value["provider"] != provider)
                        and value["expires_at"] >= now
                    )
                )
            }
            if len(self._source_authorizations) >= 128:
                raise AccountError("too many pending source authorizations")
            self._source_authorizations[authorization_id] = {
                "owner": owner,
                "provider": provider,
                "method": "rclone-browser-helper",
                "scopes": scopes,
                "state": "pending",
                "expires_at": now + 600,
            }
        return {
            "state": "client_authorize_required",
            "authorization_id": authorization_id,
            "provider": provider,
            "authorization_method": "rclone-browser-helper",
            "scopes": scopes,
            "command": command,
            "instructions": [
                "Run this command on a computer with a browser and rclone.",
                "Sign in to the provider and approve only the listed read-only permissions.",
                "Submit the resulting token using the secure completion form within 10 minutes.",
            ],
            "expires_in": 600,
            "pairing_expires_in_ms": 600_000,
        }

    def _authorize(self, args, principal):
        provider = args.get("provider")
        if provider == "google_drive":
            if args.get("action", "begin") == "begin":
                if self.google_login.status(principal)["configured"]:
                    return self.google_login.begin(principal)
                return self._begin_rclone_authorization(provider, principal)
            if args.get("action") == "poll":
                return self._authorization(args, principal)
            raise AccountError("unsupported Google authorization action")
        if provider == "onedrive":
            if args.get("action", "begin") != "begin":
                raise AccountError("unsupported OneDrive authorization action")
            if self.microsoft_login.status(principal)["configured"]:
                return self.microsoft_login.begin(principal)
            return self._begin_rclone_authorization(provider, principal)
        if provider == "gitlab" and self.gitlab_login is not None:
            if args.get("action", "begin") == "begin":
                return self.gitlab_login.begin(principal)
            if args.get("action") == "poll":
                return self._authorization(args, principal)
            raise AccountError("unsupported GitLab authorization action")
        if provider != "github" or self.github_login is None:
            raise AccountError(
                "provider authorization is not configured; attach an authorized profile"
            )
        if args.get("action", "begin") == "begin":
            return self.github_login.begin(principal)
        if args.get("action") == "poll":
            return self._authorization(args, principal)
        raise AccountError("unsupported provider authorization action")

    def _authorization(self, args, principal):
        authorization_id = args.get("authorization_id")
        if isinstance(authorization_id, str) and authorization_id.startswith("google:"):
            return self.google_login.poll(principal, authorization_id)
        if isinstance(authorization_id, str) and authorization_id.startswith(
            "microsoft:"
        ):
            return self.microsoft_login.poll(principal, authorization_id)
        if isinstance(authorization_id, str) and authorization_id.startswith("gitlab:"):
            if not self.gitlab_login:
                return {"state": "not_configured"}
            return self.gitlab_login.poll(principal, authorization_id)
        if isinstance(authorization_id, str) and authorization_id.startswith("auth:"):
            with self._source_authorization_lock:
                flow = self._source_authorizations.get(authorization_id)
                if not flow or flow["owner"] != self._owner(principal):
                    raise AccountError("source authorization unavailable")
                now = time.monotonic()
                if flow["expires_at"] <= now:
                    del self._source_authorizations[authorization_id]
                    return {
                        "authorization_id": authorization_id,
                        "provider": flow["provider"],
                        "state": "expired",
                    }
                state = flow["state"]
                result = {
                    "authorization_id": authorization_id,
                    "provider": flow["provider"],
                    "state": "connected"
                    if state == "connected"
                    else "client_authorize_required",
                    "authorization_method": flow["method"],
                    "scopes": list(flow["scopes"]),
                }
                if state == "connected":
                    result["account_id"] = flow["account_id"]
                else:
                    result["pairing_expires_in_ms"] = max(
                        0, int((flow["expires_at"] - now) * 1000)
                    )
                return result
        if self.github_login is None:
            return {"state": "not_configured"}
        return self.github_login.poll(principal, authorization_id)

    def _store_google_account(self, principal, credential_ref, metadata):
        owner = self._owner(principal)
        identity = metadata.get("provider_identity") if isinstance(metadata, dict) else None
        provider_identity_id = identity.get("provider_id") if isinstance(identity, dict) else None
        display_identity = identity.get("display") if isinstance(identity, dict) else None
        verified = (
            isinstance(provider_identity_id, str)
            and 1 <= len(provider_identity_id) <= 256
            and not any(ord(char) < 32 or ord(char) == 127 for char in provider_identity_id)
            and isinstance(display_identity, str)
            and 1 <= len(display_identity) <= 320
            and display_identity.strip() == display_identity
            and not any(ord(char) < 32 or ord(char) == 127 for char in display_identity)
        )
        if verified:
            account_identity = json.dumps(
                [owner, provider_identity_id], separators=(",", ":")
            )
            account_id = "google_drive:" + hashlib.sha256(
                account_identity.encode()
            ).hexdigest()[:32]
            external_account_id = provider_identity_id
            label = display_identity
        else:
            # Never reuse the legacy owner-only Google account identity when
            # the provider did not return enough metadata to compare accounts.
            account_id = "google_drive:unverified:" + uuid.uuid4().hex
            external_account_id = account_id
            label = "Google Drive"
        now = self.clock()
        self._ensure_schema()
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET external_account_id=excluded.external_account_id,label=excluded.label,credential_ref=excluded.credential_ref,method=excluded.method,scopes_json=excluded.scopes_json,state='connected' WHERE source_account_profiles.owner_key=excluded.owner_key",
                (
                    account_id,
                    owner,
                    "google_drive",
                    external_account_id,
                    label,
                    credential_ref,
                    metadata.get("method", "google-oauth2-pkce"),
                    json.dumps(metadata.get("scopes", [])),
                    "connected",
                    now,
                ),
            )
        return account_id

    @staticmethod
    def _lookup_google_identity(principal, access_token):
        """Read Drive's existing-scope account identity; never infer from a label."""
        client = GoogleDriveClient(
            access_token,
            principal={
                "agent": getattr(principal, "agent", "google-drive"),
                "deployment": getattr(principal, "deployment", "google-drive"),
                "workspace": getattr(principal, "workspace", None),
            },
        )
        about, _ = client._json(
            "https://www.googleapis.com/drive/v3/about?fields=user(permissionId,emailAddress)",
            max_bytes=16_384,
        )
        user = about.get("user") if isinstance(about, dict) else None
        provider_id = user.get("permissionId") if isinstance(user, dict) else None
        email = user.get("emailAddress") if isinstance(user, dict) else None
        if (
            not isinstance(provider_id, str)
            or not 1 <= len(provider_id) <= 256
            or any(ord(char) < 32 or ord(char) == 127 for char in provider_id)
            or not isinstance(email, str)
            or not 1 <= len(email) <= 320
            or email.strip() != email
            or any(ord(char) < 32 or ord(char) == 127 for char in email)
        ):
            return None
        return {"provider_id": provider_id, "display": email}

    def _store_microsoft_account(self, principal, credential_ref, metadata):
        """Bind a browser-consented Microsoft drive to this owner, not a CLI profile."""
        owner = self._owner(principal)
        drive_id = metadata.get("drive_id")
        drive_type = metadata.get("drive_type")
        if (
            not isinstance(drive_id, str)
            or not 1 <= len(drive_id) <= 256
            or any(ord(char) < 32 for char in drive_id)
            or drive_type not in {"personal", "business", "documentLibrary"}
        ):
            raise AccountError("OneDrive account details could not be verified")
        account_id = (
            "onedrive:"
            + hashlib.sha256(
                json.dumps([owner, drive_id], separators=(",", ":")).encode()
            ).hexdigest()[:32]
        )
        self._ensure_schema()
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET credential_ref=excluded.credential_ref,method=excluded.method,scopes_json=excluded.scopes_json,state='connected' WHERE source_account_profiles.owner_key=excluded.owner_key",
                (
                    account_id,
                    owner,
                    "onedrive",
                    drive_id,
                    "Microsoft OneDrive",
                    credential_ref,
                    "microsoft-device-code",
                    json.dumps(
                        metadata.get("scopes", ["Files.Read", "offline_access"])
                    ),
                    "connected",
                    self.clock(),
                ),
            )
        return account_id

    def complete_authorization(
        self, principal, authorization_id, credential_json, provider_metadata=None
    ):
        """Import a provider-specific rclone token through the secret route."""
        owner = self._owner(principal)
        if not isinstance(authorization_id, str) or not re.fullmatch(
            r"auth:[0-9a-f]{32}", authorization_id
        ):
            raise AccountError("source authorization unavailable")
        with self._source_authorization_lock:
            flow = self._source_authorizations.get(authorization_id)
            if not flow or flow["owner"] != owner or flow["state"] != "pending":
                raise AccountError("source authorization unavailable")
            if flow["expires_at"] <= time.monotonic():
                del self._source_authorizations[authorization_id]
                raise AccountError("source authorization expired")
            flow["state"] = "exchanging"
        try:
            result = self._complete_rclone_authorization(
                principal, authorization_id, credential_json, provider_metadata, flow
            )
        except BaseException:
            with self._source_authorization_lock:
                if self._source_authorizations.get(authorization_id) is flow:
                    del self._source_authorizations[authorization_id]
            raise
        with self._source_authorization_lock:
            if self._source_authorizations.get(authorization_id) is flow:
                flow["state"] = "connected"
                flow["account_id"] = result["account_id"]
        return result

    def _complete_rclone_authorization(
        self, principal, authorization_id, credential_json, provider_metadata, flow
    ):
        import configparser
        import datetime
        import tempfile
        import uuid

        owner = self._owner(principal)
        provider = flow.get("provider")
        if provider not in {"google_drive", "onedrive"}:
            raise AccountError("source authorization unavailable")
        display_provider = "Google Drive" if provider == "google_drive" else "OneDrive"
        if (
            not isinstance(credential_json, str)
            or not credential_json
            or "\x00" in credential_json
        ):
            raise AccountError(f"invalid {display_provider} authorization response")
        try:
            credential_size = len(credential_json.encode("utf-8"))
        except UnicodeError:
            raise AccountError(
                f"invalid {display_provider} authorization response"
            ) from None
        if credential_size > 8192:
            raise AccountError(f"invalid {display_provider} authorization response")
        try:

            def reject_duplicates(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate JSON member")
                    result[key] = value
                return result

            token = json.loads(
                credential_json,
                object_pairs_hook=reject_duplicates,
                parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
            )
        except (json.JSONDecodeError, UnicodeError, ValueError):
            raise AccountError(
                f"invalid {display_provider} authorization response"
            ) from None
        allowed = {
            "access_token",
            "token_type",
            "refresh_token",
            "expiry",
            "expires_in",
            "scope",
            "scopes",
        }
        if (
            not isinstance(token, dict)
            or set(token) - allowed
            or not {"access_token", "token_type", "refresh_token"}.issubset(token)
            or any(
                not isinstance(token.get(key), str)
                or not token[key]
                or len(token[key]) > 4096
                or not token[key].isascii()
                or any(ch.isspace() for ch in token[key])
                or any(ord(ch) < 32 for ch in token[key])
                for key in ("access_token", "token_type", "refresh_token")
            )
            or token["token_type"].lower() != "bearer"
            or (
                "expires_in" in token
                and (
                    type(token["expires_in"]) is not int
                    or token["expires_in"] < 0
                    or token["expires_in"] > 31_536_000
                )
            )
        ):
            raise AccountError(f"invalid {display_provider} authorization response")
        scope_keys = [key for key in ("scope", "scopes") if key in token]
        if len(scope_keys) > 1:
            raise AccountError(f"invalid {display_provider} authorization scope")
        if scope_keys:
            scope_claim = token[scope_keys[0]]
            if scope_claim is None:
                raise AccountError(f"invalid {display_provider} authorization scope")
            values = (
                scope_claim.split() if isinstance(scope_claim, str) else scope_claim
            )
            if provider == "google_drive" and isinstance(values, list):
                values = [
                    "https://www.googleapis.com/auth/drive.readonly"
                    if value == "drive.readonly"
                    else value
                    for value in values
                ]
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(value, str) for value in values)
                or len(values) != len(set(values))
                or set(values) - set(flow["scopes"])
            ):
                raise AccountError(f"invalid {display_provider} authorization scope")
        if "expiry" in token:
            if not isinstance(token["expiry"], str) or len(token["expiry"]) > 64:
                raise AccountError(f"invalid {display_provider} authorization response")
            try:
                expiry = datetime.datetime.fromisoformat(
                    token["expiry"].replace("Z", "+00:00")
                )
            except ValueError:
                raise AccountError(
                    f"invalid {display_provider} authorization response"
                ) from None
            if expiry.tzinfo is None or expiry.utcoffset() is None:
                raise AccountError(f"invalid {display_provider} authorization response")
            token["expiry"] = (
                expiry.astimezone(datetime.timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
        elif "expires_in" in token:
            expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                seconds=token["expires_in"]
            )
            token["expiry"] = expiry.isoformat().replace("+00:00", "Z")
        else:
            raise AccountError(f"invalid {display_provider} authorization response")
        metadata = {} if provider_metadata is None else provider_metadata
        if not isinstance(metadata, dict) or set(metadata) - {"drive_id", "drive_type"}:
            raise AccountError(f"invalid {display_provider} provider metadata")
        try:
            if provider == "onedrive":
                drive, _ = OneDriveClient(token["access_token"])._json(
                    "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType"
                )
                external_account_id = (
                    drive.get("id") if isinstance(drive, dict) else None
                )
                drive_type = drive.get("driveType") if isinstance(drive, dict) else None
                if (
                    not isinstance(external_account_id, str)
                    or not external_account_id
                    or len(external_account_id) > 256
                    or any(ord(ch) < 32 for ch in external_account_id)
                    or drive_type not in {"personal", "business", "documentLibrary"}
                    or (
                        metadata.get("drive_id") is not None
                        and metadata["drive_id"] != external_account_id
                    )
                    or (
                        metadata.get("drive_type") is not None
                        and metadata["drive_type"] != drive_type
                    )
                ):
                    raise AccountError("OneDrive account details could not be verified")
                config_fields = {
                    "type": "onedrive",
                    "drive_id": external_account_id,
                    "drive_type": drive_type,
                    "access_scopes": "Files.Read offline_access",
                }
            else:
                about, _ = GoogleDriveClient(token["access_token"])._json(
                    "https://www.googleapis.com/drive/v3/about?fields=user(permissionId,emailAddress)"
                )
                user = about.get("user") if isinstance(about, dict) else None
                external_account_id = (
                    user.get("permissionId") if isinstance(user, dict) else None
                )
                label = user.get("emailAddress") if isinstance(user, dict) else None
                if (
                    not isinstance(external_account_id, str)
                    or not external_account_id
                    or len(external_account_id) > 256
                    or any(ord(ch) < 32 for ch in external_account_id)
                ):
                    raise AccountError(
                        "Google Drive account details could not be verified"
                    )
                config_fields = {"type": "drive", "scope": "drive.readonly"}
        except ConnectorError:
            raise AccountError(
                f"{display_provider} account details could not be verified"
            ) from None
        with self._source_authorization_lock:
            if (
                self._source_authorizations.get(authorization_id) is not flow
                or flow["expires_at"] <= time.monotonic()
            ):
                raise AccountError("source authorization expired")
        if provider == "google_drive" and metadata:
            raise AccountError("invalid Google Drive provider metadata")

        profile_key = uuid.uuid4().hex
        account_id = provider + ":" + profile_key
        credential_ref = "rclone:" + profile_key
        profile_dir = self.data_root / "rclone-profiles"
        created = not profile_dir.exists()
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if profile_dir.is_symlink() or not profile_dir.is_dir():
            raise AccountError("OneDrive profile directory is invalid")
        if os.name == "posix":
            if profile_dir.stat().st_uid != os.geteuid():
                raise AccountError("OneDrive profile directory owner mismatch")
            if created:
                os.chmod(profile_dir, 0o700)
            elif profile_dir.stat().st_mode & 0o077:
                raise AccountError("OneDrive profile directory must be private")
        config_path = profile_dir / f"{profile_key}.conf"
        parser = configparser.ConfigParser(interpolation=None)
        parser["palimpsest"] = {
            **config_fields,
            "token": json.dumps(token, separators=(",", ":")),
        }
        fd, temp_path = tempfile.mkstemp(prefix=f".{provider}-", dir=profile_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                parser.write(output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp_path, config_path)
            os.chmod(config_path, 0o600)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            try:
                config_path.unlink()
            except OSError:
                pass
            raise
        now = self.clock()
        method = (
            "onedrive-cli-oauth" if provider == "onedrive" else "google-drive-cli-oauth"
        )
        scopes = list(flow["scopes"])
        try:
            self._ensure_schema()
            with self.store._connection(write=True) as db:
                db.execute(
                    "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        account_id,
                        owner,
                        provider,
                        external_account_id,
                        label
                        if provider == "google_drive"
                        and isinstance(label, str)
                        and label
                        else display_provider,
                        credential_ref,
                        method,
                        json.dumps(scopes),
                        "connected",
                        now,
                    ),
                )
        except Exception:
            try:
                config_path.unlink()
            except OSError:
                pass
            raise
        return {
            "state": "connected",
            "account_id": account_id,
            "provider": provider,
            "label": label
            if provider == "google_drive" and isinstance(label, str) and label
            else display_provider,
            "authorization_method": method,
            "scopes": scopes,
        }

    def _ensure_schema(self):
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_account_profiles(account_id TEXT PRIMARY KEY, owner_key TEXT NOT NULL, provider TEXT NOT NULL, external_account_id TEXT NOT NULL, label TEXT NOT NULL, credential_ref TEXT NOT NULL, method TEXT NOT NULL, scopes_json TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_account_selections(selection_id TEXT PRIMARY KEY, owner_key TEXT NOT NULL, account_id TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL, selection_json TEXT NOT NULL, created_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS source_account_selections_owner ON source_account_selections(owner_key,account_id)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_account_bindings(binding_id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE, owner_key TEXT NOT NULL, account_id TEXT NOT NULL, selection_id TEXT NOT NULL, provider TEXT NOT NULL, selection_json TEXT NOT NULL, provider_cursor TEXT, indexed_revision TEXT, generation INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'active', share_with_workspace INTEGER NOT NULL DEFAULT 0, last_attempt TEXT, last_success TEXT, last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(source_account_bindings)")
            }
            for name, definition in (
                ("share_with_workspace", "INTEGER NOT NULL DEFAULT 0"),
                ("last_attempt", "TEXT"),
                ("last_success", "TEXT"),
                ("last_error", "TEXT"),
            ):
                if name not in columns:
                    db.execute(
                        f"ALTER TABLE source_account_bindings ADD COLUMN {name} {definition}"
                    )
            db.execute(
                "CREATE INDEX IF NOT EXISTS source_account_bindings_owner ON source_account_bindings(owner_key,provider)"
            )

    def _store_authorized_account(self, principal, credential_ref, metadata):
        import json

        owner = self._owner(principal)
        account_id = "github:" + hashlib.sha256(owner.encode()).hexdigest()[:24]
        now = self.clock()
        self._ensure_schema()
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET credential_ref=excluded.credential_ref,method=excluded.method,scopes_json=excluded.scopes_json,state='connected'",
                (
                    account_id,
                    owner,
                    "github",
                    "github.com",
                    "GitHub account",
                    credential_ref,
                    metadata.get("method", "github-cli-device"),
                    json.dumps(metadata.get("scopes", [])),
                    "connected",
                    now,
                ),
            )

    def _store_gitlab_account(self, principal, credential_ref, metadata):
        owner = self._owner(principal)
        account_id = "gitlab:" + hashlib.sha256(owner.encode()).hexdigest()[:24]
        profile_path = self.gitlab_login.profile_path(credential_ref, principal)
        if not profile_path or not profile_path.is_dir():
            raise AccountError("GitLab authorization profile unavailable")
        self._ensure_schema()
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET credential_ref=excluded.credential_ref,method=excluded.method,scopes_json=excluded.scopes_json,state='connected' WHERE source_account_profiles.owner_key=excluded.owner_key",
                (
                    account_id,
                    owner,
                    "gitlab",
                    "gitlab.com",
                    "GitLab account",
                    credential_ref,
                    "gitlab-cli-device",
                    json.dumps(GitLabDeviceLogin.SCOPES),
                    "connected",
                    self.clock(),
                ),
            )

    def _dynamic_profile(self, account_id, owner):
        try:
            with self.store._connection() as db:
                row = db.execute(
                    "SELECT * FROM source_account_profiles WHERE account_id=? AND owner_key=?",
                    (account_id, owner),
                ).fetchone()
        except Exception:
            row = None
        if not row:
            return None
        profile = ProviderProfile(
            profile_id=row["account_id"],
            provider=row["provider"],
            owner=row["owner_key"],
            external_account_id=row["external_account_id"],
            credential_ref=row["credential_ref"],
            config_path=(
                str(
                    self.data_root
                    / "rclone-profiles"
                    / (row["credential_ref"][7:] + ".conf")
                )
                if row["provider"] in {"onedrive", "google_drive"}
                and row["method"] in {"onedrive-cli-oauth", "google-drive-cli-oauth"}
                and re.fullmatch(r"rclone:[0-9a-f]{32}", row["credential_ref"])
                else None
            ),
            remote="palimpsest"
            if row["provider"] in {"onedrive", "google_drive"}
            and row["method"] in {"onedrive-cli-oauth", "google-drive-cli-oauth"}
            else None,
            scopes=tuple(json.loads(row["scopes_json"])),
            authorization_method=row["method"],
            state=row["state"],
        )
        self.catalog.profiles[profile.profile_id] = profile
        return profile

    def _profile(self, account_id, owner):
        profile = self._dynamic_profile(account_id, owner) or self.catalog.profiles.get(
            account_id
        )
        if not profile or profile.owner != owner:
            raise AccountError("provider account unavailable")
        return profile

    def _attach(self, args, principal):
        import json
        import uuid

        owner = self._owner(principal)
        account_id = args.get("account_id")
        selection_id = args.get("selection_id")
        share_with_workspace = args.get("share_with_workspace", False)
        if type(share_with_workspace) is not bool:
            raise AccountError("share_with_workspace must be boolean")
        refresh_interval = args.get("refresh_interval_seconds", 120)
        if type(refresh_interval) is not int or not (15 <= refresh_interval <= 86400):
            raise AccountError("refresh interval must be between 15 and 86400 seconds")
        profile = self._profile(account_id, owner)
        if profile.state != "connected":
            raise AccountError("provider account requires setup or reauthorization")
        selection = self.selections.get(account_id, {}).get(selection_id)
        if selection is None:
            try:
                with self.store._connection() as db:
                    found = db.execute(
                        "SELECT selection_json FROM source_account_selections WHERE selection_id=? AND account_id=? AND owner_key=?",
                        (selection_id, account_id, owner),
                    ).fetchone()
                selection = json.loads(found["selection_json"]) if found else None
            except Exception:
                selection = None
        if not selection:
            raise AccountError("source selection unavailable")
        if profile.provider in {"github", "gitlab"} and selection.get("scope_review_version") == 1:
            try:
                self._revalidate_repository_selection(profile, selection, principal)
            except RepositoryScopeChanged:
                return {
                    "state": "scope_changed",
                    "code": "repository_scope_changed",
                    "changed": False,
                    "message": "Repository default or selected branch changed. Browse repositories and branches, then explicitly choose the current scope.",
                }
        now = self.clock()
        source_acl = [
            {"workspace": principal.workspace}
            if share_with_workspace
            else {
                "agent": principal.agent,
                "deployment": principal.deployment,
                "workspace": principal.workspace,
            }
        ]
        receipt = {
            "provider": profile.provider,
            "principal": {
                "agent": principal.agent,
                "deployment": principal.deployment,
                "workspace": principal.workspace,
            },
            "external_account_id": profile.external_account_id,
            "credential_ref": profile.credential_ref or profile.profile_id,
            "authorized_at": now,
            "method": profile.authorization_method,
            "scopes": list(profile.scopes),
        }
        binding_id = str(uuid.uuid4())
        with self.store.transaction() as db:
            self._ensure_schema()
            initialize_knowledge = getattr(self.knowledge, "initialize", None)
            knowledge_ready = getattr(self.knowledge, "_ready", None)
            if callable(initialize_knowledge) and callable(knowledge_ready):
                has_knowledge_schema = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
                ).fetchone()
                if has_knowledge_schema:
                    knowledge_ready(db)
                else:
                    initialize_knowledge()
            source = self.knowledge.register_attached_source(
                receipt=receipt,
                label=args.get(
                    "label", selection.get("label", profile.external_account_id)
                ),
                acl=source_acl,
                principal=principal,
            )
            db.execute(
                "INSERT INTO source_account_bindings(binding_id,source_id,owner_key,account_id,selection_id,provider,selection_json,provider_cursor,indexed_revision,generation,state,share_with_workspace,created_at,updated_at) VALUES(?,?,?,?,?,?,?,NULL,NULL,?,'active',?,?,?)",
                (
                    binding_id,
                    source["source_id"],
                    owner,
                    account_id,
                    selection_id,
                    profile.provider,
                    json.dumps(selection, sort_keys=True, separators=(",", ":")),
                    source.get("generation", 0),
                    int(share_with_workspace),
                    now,
                    now,
                ),
            )
            from .source_refresh import register_refresh_job

            register_refresh_job(db, source["source_id"], principal, refresh_interval)
        return {
            "source_id": source["source_id"],
            "binding_id": binding_id,
            "state": "active",
            "generation": source.get("generation", 0),
        }

    def _revalidate_repository_selection(self, profile, selection, principal):
        """Refuse a repository attach if its reviewed default/ref has moved."""
        required = ("host", "repository", "default_branch", "ref", "revision_id")
        if any(not isinstance(selection.get(key), str) or not selection[key] for key in required):
            raise AccountError("Repository scope details are incomplete. Browse the repository and branch again before attaching.")
        token = self.credential_resolver(profile.credential_ref, principal)
        if not token:
            raise AccountError("provider account requires reauthorization")
        identity = {"agent": principal.agent, "deployment": principal.deployment, "workspace": principal.workspace}
        try:
            if profile.provider == "github":
                if selection.get("host") != "github.com" or not selection.get("owner") or not selection.get("repo"):
                    raise AccountError("Repository scope is invalid. Browse the repository and branch again.")
                current = GitHubClient(token, principal=identity).repository_scope(
                    selection["owner"], selection["repo"], selection["ref"]
                )
            else:
                if selection.get("host") != "gitlab.com" or not selection.get("project"):
                    raise AccountError("Repository scope is invalid. Browse the repository and branch again.")
                current = GitLabClient(token, principal=identity).repository_scope(
                    selection["project"], selection["ref"]
                )
        except ConnectorError as exc:
            if exc.status == 404:
                raise RepositoryScopeChanged(
                    "The selected repository branch is no longer available. Browse branches and explicitly choose a replacement."
                ) from None
            raise
        compare = ("host", "repository", "default_branch", "ref", "revision_id", "is_fork", "upstream")
        changed = [key for key in compare if selection.get(key) != current.get(key)]
        if changed:
            raise RepositoryScopeChanged(
                "The repository default or selected branch changed since review. Browse repositories and branches, then explicitly choose the current scope. No source was attached. (changed fields: "
                + ", ".join(changed)
                + ")"
            )

    def _refresh(self, args, principal):
        source_id = args.get("source_id")
        owner = self._owner(principal)
        with self.store._connection() as db:
            binding = db.execute(
                "SELECT 1 FROM source_account_bindings WHERE source_id=? AND owner_key=?",
                (source_id, owner),
            ).fetchone()
        if binding is None:
            raise AccountError("source binding unavailable")
        from .source_refresh import refresh_lease
        started_at = time.time()
        try:
            with refresh_lease(self.store, source_id, principal):
                return self._refresh_under_lease(args, principal, started_at)
        except Exception as exc:
            failure = {"code": "refresh_failed"}
            if isinstance(exc, ConnectorError):
                failure["code"] = (
                    "provider_access_lost"
                    if exc.status in {401, 403, 404} and not exc.transient
                    else "provider_unavailable"
                )
                failure["stage"] = "fetch"
            elif type(exc).__name__ == "KnowledgeInputFailure":
                failure["code"] = "source_parse_failed"
                failure["stage"] = "parse"
                reason = getattr(exc, "reason_code", None)
                if isinstance(reason, str):
                    failure["reason"] = reason
            elif type(exc).__name__ == "KnowledgeConflict":
                failure["code"] = "source_changed"
            elif type(exc).__name__ == "IdempotencyConflict":
                failure["code"] = "refresh_in_progress"
            try:
                with self.store.transaction() as db:
                    current = db.execute(
                        "SELECT 1 FROM source_account_bindings WHERE source_id=? AND owner_key=?",
                        (source_id, owner),
                    ).fetchone()
                    if current:
                        from .source_refresh import record_refresh_run

                        record_refresh_run(
                            db,
                            source_id,
                            started_at=started_at,
                            state="failed",
                            failure=failure,
                        )
            except Exception:
                # A refresh failure remains the caller-visible outcome even if
                # the optional receipt could not be persisted.
                pass
            raise

    def _refresh_under_lease(self, args, principal, run_started_at=None):
        import json

        from .knowledge_sources import KnowledgeConflict, KnowledgeInputFailure

        owner = self._owner(principal)
        source_id = args.get("source_id")
        with self.store._connection() as db:
            row = db.execute(
                "SELECT * FROM source_account_bindings WHERE source_id=? AND owner_key=?",
                (source_id, owner),
            ).fetchone()
        if row is None:
            raise AccountError("source binding unavailable")
        binding = dict(row)
        profile = self._profile(binding["account_id"], owner)
        from .source_policy import (
            INTERNAL_KEY,
            pack_selection,
            policy_matches,
            unpack_selection,
        )

        selection, indexing_policy, full_reconciliation_pending = unpack_selection(
            binding["selection_json"]
        )
        raw_selection = json.loads(binding["selection_json"])
        policy_metadata_stored = isinstance(raw_selection, dict) and INTERNAL_KEY in raw_selection
        if full_reconciliation_pending:
            # Do not let a provider delta cursor skip records after a policy widens.
            selection.pop("delta_token", None)
        elif binding["provider_cursor"] and profile.provider == "onedrive":
            selection["delta_token"] = binding["provider_cursor"]
        # Fetch outside the write transaction; the engine's expected_generation
        # CAS rejects a superseded worker before it can publish evidence/cursor.
        inspected = self.knowledge.dispatch(
            "source_inspect", {"source_id": source_id}, principal
        )
        current_generation = inspected.get("state", {}).get(
            "generation", binding["generation"]
        )
        if binding["generation"] != current_generation:
            raise KnowledgeConflict("source binding generation conflict")
        expected = args.get("expected_generation")
        if type(expected) is not int:
            raise AccountError("expected_generation must be an integer")
        if expected != current_generation:
            raise KnowledgeConflict("source generation conflict")
        with self.store._connection() as db:
            identity_rows = db.execute(
                "SELECT external_id,path FROM knowledge_documents WHERE source_id=? AND state='active' ORDER BY path LIMIT 20001",
                (source_id,),
            ).fetchall()
        if len(identity_rows) > 20000:
            raise AccountError(
                "repository path identity limit exceeded; perform explicit full reconciliation"
            )
        path_identities = {
            row["path"]: row["external_id"]
            for row in identity_rows
            if row["path"] and row["external_id"]
        }
        try:
            fetched = self.catalog.fetch(
                principal,
                profile.profile_id,
                selection,
                indexed_revision=(
                    None
                    if full_reconciliation_pending
                    else binding.get("indexed_revision")
                ),
                event_truncated=bool(args.get("event_truncated")),
                path_identities=path_identities,
            )
        except ConnectorError as exc:
            status = exc.status
            if status == 401:
                self._mark_reauth(profile, owner)
            error_code = "provider_unavailable"
            next_state = "active"
            next_generation = current_generation
            if status in {401, 403, 404} and not exc.transient:
                try:
                    suspended = self.knowledge.suspend_attached_source(
                        source_id, current_generation, principal
                    )
                    next_generation = suspended["generation"]
                    next_state = "access_lost"
                    error_code = "provider_access_lost"
                except Exception:
                    # A concurrent ACL/source mutation already changed generation;
                    # preserve that result and don't mask the provider failure.
                    error_code = "source_changed_during_access_check"
            self._record_refresh_failure(
                source_id,
                owner,
                next_generation,
                next_state,
                error_code,
                expected_binding_generation=current_generation,
                expected_source_generation=(
                    next_generation if next_state == "access_lost" else current_generation
                ),
                expected_source_state=(
                    "access_lost"
                    if next_state == "access_lost"
                    else inspected["state"]["state"]
                ),
            )
            raise
        provider_records = fetched.get("records", fetched.get("files", []))
        if not isinstance(provider_records, list):
            raise AccountError("connector returned invalid source records")
        # `reconciled` describes webhook/event truncation semantics for several
        # connectors; it is not the provider's full-list completion signal.
        complete = bool(fetched.get("complete", False)) and not bool(
            fetched.get("partial", False)
        )
        records = []
        excluded_external_ids = set()
        provider_deleted_ids = set()
        for record in provider_records:
            if not isinstance(record, dict) or record.get("deleted") is True:
                records.append(record)
                if isinstance(record, dict):
                    external_id = record.get("external_id", record.get("source_key"))
                    if isinstance(external_id, str):
                        provider_deleted_ids.add(external_id)
                continue
            external_id = record.get("external_id", record.get("source_key"))
            path = record.get(
                "path", external_id
            )
            try:
                admitted = policy_matches(path, indexing_policy)
            except ContractError as exc:
                raise AccountError("source policy could not classify an indexed path") from exc
            if admitted:
                records.append(record)
            elif isinstance(external_id, str):
                # A rename/move can change an existing identity to a path the
                # policy excludes. The stored old path remains admitted, so
                # the inventory sweep alone cannot detect that transition.
                excluded_external_ids.add(external_id)
        requested_replace_missing = args.get("replace_missing", True)
        if type(requested_replace_missing) is not bool:
            raise AccountError("replace_missing must be a boolean")
        # Widening can clear its reconciliation marker only after a complete
        # full-source replacement. A caller's ordinary partial-sync preference
        # cannot turn that required inventory pass into an incremental merge.
        replace_missing = bool(
            complete
            and (requested_replace_missing or full_reconciliation_pending)
        )
        reconciliation_succeeded = bool(
            full_reconciliation_pending and complete and replace_missing
        )
        policy_withdrawals = 0
        record_external_ids = {
            record.get("external_id", record.get("source_key"))
            for record in records
            if isinstance(record, dict)
        }
        active_external_ids = {row["external_id"] for row in identity_rows}
        for external_id in (
            excluded_external_ids
            & active_external_ids
            - provider_deleted_ids
        ):
            if external_id not in record_external_ids:
                records.append(
                    {
                        "external_id": external_id,
                        "revision": "policy-withdrawn-v1",
                        "deleted": True,
                    }
                )
                record_external_ids.add(external_id)
                policy_withdrawals += 1
        if not replace_missing and (
            indexing_policy["include_prefixes"] or indexing_policy["exclude_patterns"]
        ):
            for row in identity_rows:
                path = row["path"] or row["external_id"]
                try:
                    admitted = policy_matches(path, indexing_policy)
                except ContractError as exc:
                    raise AccountError("source policy could not classify an indexed path") from exc
                if not admitted and row["external_id"] not in record_external_ids:
                    records.append(
                        {
                            "external_id": row["external_id"],
                            "revision": "policy-withdrawn-v1",
                            "deleted": True,
                        }
                    )
                    record_external_ids.add(row["external_id"])
                    policy_withdrawals += 1
        if full_reconciliation_pending and not reconciliation_succeeded:
            new_revision = binding.get("indexed_revision")
            new_cursor = binding.get("provider_cursor")
        else:
            new_revision = (
                fetched.get("revision")
                or fetched.get("delta_token")
                or binding.get("indexed_revision")
            )
            new_cursor = fetched.get("delta_token") or binding.get("provider_cursor")
        # The history receipt may show a provider revision label, but never an
        # engine UUID, delta cursor, or arbitrary connector metadata.
        history_revision = _refresh_history_provider_revision(
            profile.provider, fetched.get("revision")
        )
        if new_cursor is not None and (
            not isinstance(new_cursor, str) or len(new_cursor) > 8192
        ):
            raise AccountError("provider cursor limit exceeded")
        now = self.clock()

        def finalize(db, source_row, result):
            from .source_refresh import record_refresh_run, record_refresh_success

            if source_row["state"] == "access_lost":
                self.knowledge.resume_attached_source(
                    db, source_id, expected, principal
                )
            record_refresh_success(db, source_id, principal)
            history_state = "partial" if fetched.get("partial") is True else "completed"
            record_refresh_run(
                db,
                source_id,
                started_at=run_started_at if run_started_at is not None else time.time(),
                state=history_state,
                revision=history_revision,
                metrics={
                    **result,
                    "coverage": "partial"
                    if fetched.get("partial") is True
                    else "full_inventory"
                    if complete
                    else "incremental",
                },
            )
            selection_json = binding["selection_json"]
            if policy_metadata_stored:
                selection_json = pack_selection(
                    selection,
                    indexing_policy,
                    full_reconciliation_pending and not reconciliation_succeeded,
                )
            changed = db.execute(
                "UPDATE source_account_bindings SET provider_cursor=?,indexed_revision=?,generation=?,state='active',selection_json=?,last_attempt=?,last_success=?,last_error=NULL,updated_at=? WHERE source_id=? AND owner_key=? AND generation=? AND selection_json=?",
                (
                    new_cursor,
                    new_revision,
                    source_row["generation"] + 1,
                    selection_json,
                    now,
                    now,
                    now,
                    source_id,
                    owner,
                    binding["generation"],
                    binding["selection_json"],
                ),
            ).rowcount
            if changed != 1:
                raise KnowledgeConflict("source binding changed during refresh")

        args_sync = {
            "source_id": source_id,
            "expected_generation": expected,
            "items": records,
            "replace_missing": replace_missing,
        }
        if binding["share_with_workspace"]:
            for record in records:
                record["acl"] = [{"workspace": principal.workspace}]
        deletion_capability = (
            indexing_policy["include_prefixes"]
            or indexing_policy["exclude_patterns"]
        )

        def publish():
            if deletion_capability:
                return self.knowledge.sync_with_finalizer(
                    args_sync,
                    principal,
                    finalize,
                    internal_deletion_limit=20000,
                )
            return self.knowledge.sync_with_finalizer(args_sync, principal, finalize)

        try:
            if inspected.get("state", {}).get("state") == "access_lost":
                with self.store.transaction() as db:
                    self.knowledge.resume_attached_source(
                        db, source_id, expected, principal
                    )
                    result = publish()
            else:
                result = publish()
        except KnowledgeInputFailure as exc:
            with self.store._connection() as db:
                document = db.execute(
                    "SELECT id FROM knowledge_documents WHERE source_id=? AND external_id=? LIMIT 1",
                    (source_id, exc.external_id),
                ).fetchone()
            self._record_refresh_failure(
                source_id,
                owner,
                current_generation,
                "active",
                "source_parse_failed",
                expected_binding_generation=current_generation,
                expected_source_generation=current_generation,
                expected_source_state=inspected["state"]["state"],
                failure={
                    "stage": exc.stage,
                    "reason_code": exc.reason_code,
                    "path": exc.path,
                    "document_id": document["id"] if document else None,
                },
            )
            raise
        # Connector details are a small, content-free eligibility receipt. Never
        # surface provider response bodies or arbitrary connector metadata.
        allowed_skip_reasons = {
            "binary-or-invalid-utf8",
            "excluded-path",
            "missing-blob",
            "missing-path",
            "oversize",
            "oversize-content",
            "oversize-or-unknown-size",
            "unknown-size",
            "unsupported-change",
            "unsupported-format",
            "symlink",
            "file-mode",
        }
        raw_skips = fetched.get("skipped_item_details", [])
        not_indexed_items = []
        details_truncated = bool(fetched.get("skipped_item_details_truncated", False))
        if isinstance(raw_skips, list):
            for item in raw_skips[:50]:
                if not isinstance(item, dict):
                    details_truncated = True
                    continue
                path = item.get("path")
                reason = item.get("reason_code")
                if (
                    item.get("stage") != "eligibility"
                    or reason not in allowed_skip_reasons
                    or (
                        path is not None
                        and (
                            not isinstance(path, str)
                            or len(path) > 2048
                            or any(ord(char) < 32 or ord(char) == 127 for char in path)
                        )
                    )
                ):
                    details_truncated = True
                    continue
                not_indexed_items.append(
                    {"path": path, "stage": "eligibility", "reason_code": reason}
                )
        elif raw_skips:
            details_truncated = True
        if int(fetched.get("skipped_items", 0) or 0) > len(not_indexed_items):
            details_truncated = True
        raw_changed_paths = fetched.get("changed_paths")
        changed_path_receipt = (
            _changed_path_receipt(raw_changed_paths)
            if isinstance(raw_changed_paths, list)
            else None
        )
        if changed_path_receipt is not None:
            supplied_total = fetched.get("changed_paths_total")
            if type(supplied_total) is int and supplied_total >= len(
                changed_path_receipt["changed_paths"]
            ):
                changed_path_receipt["changed_paths_total"] = supplied_total
            changed_path_receipt["changed_paths_truncated"] = (
                changed_path_receipt["changed_paths_truncated"]
                or bool(fetched.get("changed_paths_truncated", False))
                or changed_path_receipt["changed_paths_total"]
                > len(changed_path_receipt["changed_paths"])
            )
        return {
            **result,
            "source_id": source_id,
            "revision": new_revision,
            "partial": bool(fetched.get("partial", False)),
            "replace_missing": replace_missing,
            "skipped_items": int(fetched.get("skipped_items", 0)),
            "withdrawn_skipped_items": int(fetched.get("withdrawn_skipped_items", 0)),
            "policy_withdrawals": policy_withdrawals,
            "full_reconciliation_required": (
                full_reconciliation_pending and not reconciliation_succeeded
            ),
            "not_indexed_items": not_indexed_items,
            "not_indexed_items_truncated": details_truncated,
            **(changed_path_receipt or {}),
        }

    def _record_refresh_failure(
        self,
        source_id,
        owner,
        generation,
        state,
        code,
        *,
        expected_binding_generation,
        expected_source_generation,
        expected_source_state,
        failure=None,
    ):
        now = self.clock()
        stored_error = code
        if isinstance(failure, dict):
            attempt_id = uuid.uuid4().hex
            payload = {
                "version": 1,
                "attempt_id": attempt_id,
                "stage": failure.get("stage"),
                "reason_code": failure.get("reason_code"),
                "created_at": now,
            }
            path = _safe_receipt_path(failure.get("path"))
            if path is not None:
                payload["path"] = path
            document_id = failure.get("document_id")
            if isinstance(document_id, str) and 1 <= len(document_id) <= 128:
                payload["document_id"] = document_id
            stored_error = "refresh-failure-v1:" + json.dumps(
                payload, sort_keys=True, separators=(",", ":")
            )
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE source_account_bindings SET generation=?,state=?,last_attempt=?,last_error=?,updated_at=? WHERE source_id=? AND owner_key=? AND generation=? AND EXISTS (SELECT 1 FROM knowledge_sources s WHERE s.id=source_account_bindings.source_id AND s.generation=? AND s.state=?)",
                (
                    generation,
                    state,
                    now,
                    stored_error,
                    now,
                    source_id,
                    owner,
                    expected_binding_generation,
                    expected_source_generation,
                    expected_source_state,
                ),
            )

    def _mark_reauth(self, profile, owner):
        import json

        self._ensure_schema()
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET state='reauth_required' WHERE source_account_profiles.owner_key=excluded.owner_key",
                (
                    profile.profile_id,
                    owner,
                    profile.provider,
                    profile.external_account_id,
                    profile.provider,
                    profile.credential_ref or "",
                    profile.authorization_method,
                    json.dumps(list(profile.scopes)),
                    "reauth_required",
                    self.clock(),
                ),
            )

    def _browse(self, args, principal):
        import json

        owner = self._owner(principal)
        account_id = args.get("account_id")
        profile = self._profile(account_id, owner)
        if (
            profile.provider == "google_drive"
            and profile.authorization_method == "google-drive-cli-oauth"
        ):
            state, reason = self._profile_status(profile, principal)
            if state != "connected":
                raise AccountError(
                    reason or "Google Drive account requires reauthorization"
                )
            requested_kind = args.get("kind", "items")
            if requested_kind not in {"items", "files", "folders"}:
                raise AccountError("unsupported Google Drive browse kind")
            parent_selection_id = args.get("parent_selection_id")
            root_path = ""
            if parent_selection_id:
                with self.store._connection() as db:
                    parent = db.execute(
                        "SELECT kind,selection_json FROM source_account_selections WHERE selection_id=? AND owner_key=? AND account_id=? AND provider='google_drive'",
                        (parent_selection_id, owner, account_id),
                    ).fetchone()
                if not parent or parent["kind"] != "folder":
                    raise AccountError("Google Drive folder selection unavailable")
                root_path = json.loads(parent["selection_json"]).get("path", "")
            adapter = RcloneDocumentConnector(
                profile.config_path,
                profile.remote,
                principal={"workspace": principal.workspace},
            )
            items = adapter.browse(root_path)
            if requested_kind == "files":
                items = [item for item in items if item["kind"] == "file"]
            elif requested_kind == "folders":
                items = [item for item in items if item["kind"] == "folder"]
            candidates = [
                (
                    _cloud_selection_id(
                        owner,
                        account_id,
                        profile.provider,
                        item["kind"],
                        item["path"],
                    ),
                    item["kind"],
                    item["name"],
                    {"path": item["path"], "kind": item["kind"]},
                )
                for item in items
            ]
            self._persist_cloud_selections(
                owner, account_id, profile.provider, candidates
            )
            return {
                "account_id": account_id,
                "kind": requested_kind,
                "enumeration_complete": True,
                "returned_count": len(candidates),
                "selections": [
                    {"selection_id": sid, "label": label, "kind": item_kind, **_cloud_preview_metadata(item)}
                    for (sid, item_kind, label, _), item in zip(candidates, items, strict=True)
                ],
            }
        if profile.provider == "google_drive":
            state, reason = self._profile_status(profile, principal)
            if state != "connected":
                raise AccountError(
                    reason or "Google Drive account requires reauthorization"
                )
            kind = args.get("kind", "items")
            if kind not in {"items", "files", "folders"}:
                raise AccountError("unsupported Google Drive browse kind")
            parent_id = "root"
            parent_selection_id = args.get("parent_selection_id")
            if parent_selection_id:
                with self.store._connection() as db:
                    parent = db.execute(
                        "SELECT kind,selection_json FROM source_account_selections WHERE selection_id=? AND owner_key=? AND account_id=? AND provider='google_drive'",
                        (parent_selection_id, owner, account_id),
                    ).fetchone()
                if not parent or parent["kind"] != "folder":
                    raise AccountError("Google Drive folder selection unavailable")
                parent_payload = json.loads(parent["selection_json"])
                folder_ids = parent_payload.get("folder_ids")
                if not isinstance(folder_ids, list) or len(folder_ids) != 1:
                    raise AccountError("Google Drive folder selection unavailable")
                parent_id = folder_ids[0]
            token = self.credential_resolver(profile.credential_ref, principal)
            if not token:
                raise AccountError("Google Drive account requires reauthorization")
            client = GoogleDriveClient(
                token,
                principal={
                    "agent": principal.agent,
                    "deployment": principal.deployment,
                    "workspace": principal.workspace,
                },
            )
            items = client.browse(parent_id, kind=kind)
            candidates = []
            for item in items:
                item_kind = item["kind"]
                payload = (
                    {"folder_ids": [item["id"]]}
                    if item_kind == "folder"
                    else {"file_ids": [item["id"]]}
                )
                candidates.append(
                    (
                        _cloud_selection_id(
                            owner, account_id, profile.provider, item_kind, item["id"]
                        ),
                        item_kind,
                        item["name"],
                        payload,
                    )
                )
            self._persist_cloud_selections(
                owner, account_id, profile.provider, candidates
            )
            return {
                "account_id": account_id,
                "kind": kind,
                "enumeration_complete": True,
                "returned_count": len(candidates),
                "selections": [
                    {"selection_id": sid, "label": label, "kind": item_kind, **_cloud_preview_metadata(item)}
                    for (sid, item_kind, label, _), item in zip(candidates, items, strict=True)
                ],
            }
        if (
            profile.provider == "onedrive"
            and profile.authorization_method == "onedrive-cli-oauth"
        ):
            state, reason = self._profile_status(profile, principal)
            if state != "connected":
                raise AccountError(
                    reason or "OneDrive account requires reauthorization"
                )
            if args.get("kind", "items") not in {"items", "files", "folders"}:
                raise AccountError("unsupported OneDrive browse kind")
            parent_selection_id = args.get("parent_selection_id")
            root_path = ""
            if parent_selection_id:
                with self.store._connection() as db:
                    parent = db.execute(
                        "SELECT kind,selection_json FROM source_account_selections WHERE selection_id=? AND owner_key=? AND account_id=? AND provider='onedrive'",
                        (parent_selection_id, owner, account_id),
                    ).fetchone()
                if not parent or parent["kind"] != "folder":
                    raise AccountError("OneDrive folder selection unavailable")
                root_path = json.loads(parent["selection_json"]).get("path", "")
            adapter = RcloneDocumentConnector(
                profile.config_path,
                profile.remote,
                principal={"workspace": principal.workspace},
            )
            items = adapter.browse(root_path)
            requested_kind = args.get("kind", "items")
            if requested_kind == "files":
                items = [item for item in items if item["kind"] == "file"]
            elif requested_kind == "folders":
                items = [item for item in items if item["kind"] == "folder"]
            candidates = [
                (
                    _cloud_selection_id(
                        owner,
                        account_id,
                        profile.provider,
                        item["kind"],
                        item["path"],
                    ),
                    item["kind"],
                    item["name"],
                    {"path": item["path"], "kind": item["kind"]},
                )
                for item in items
            ]
            self._persist_cloud_selections(
                owner, account_id, profile.provider, candidates
            )
            return {
                "account_id": account_id,
                "kind": requested_kind,
                "enumeration_complete": True,
                "returned_count": len(candidates),
                "selections": [
                    {"selection_id": sid, "label": label, "kind": item_kind, **_cloud_preview_metadata(item)}
                    for (sid, item_kind, label, _), item in zip(candidates, items, strict=True)
                ],
            }
        if (
            profile.provider == "onedrive"
            and profile.authorization_method == "microsoft-device-code"
        ):
            state, reason = self._profile_status(profile, principal)
            if state != "connected":
                raise AccountError(
                    reason or "OneDrive account requires reauthorization"
                )
            kind = args.get("kind", "items")
            if kind not in {"items", "files", "folders"}:
                raise AccountError("unsupported OneDrive browse kind")
            parent_id = "root"
            parent_selection_id = args.get("parent_selection_id")
            if parent_selection_id:
                with self.store._connection() as db:
                    parent = db.execute(
                        "SELECT kind,selection_json FROM source_account_selections WHERE selection_id=? AND owner_key=? AND account_id=? AND provider='onedrive'",
                        (parent_selection_id, owner, account_id),
                    ).fetchone()
                if not parent or parent["kind"] != "folder":
                    raise AccountError("OneDrive folder selection unavailable")
                folders = json.loads(parent["selection_json"]).get("folder_ids")
                if not isinstance(folders, list) or len(folders) != 1:
                    raise AccountError("OneDrive folder selection unavailable")
                parent_id = folders[0]
            token = self.credential_resolver(profile.credential_ref, principal)
            if not token:
                raise AccountError("OneDrive account requires reauthorization")
            client = OneDriveClient(
                token,
                principal={
                    "agent": principal.agent,
                    "deployment": principal.deployment,
                    "workspace": principal.workspace,
                },
            )
            candidates = []
            items = client.browse(parent_id, kind=kind)
            for item in items:
                item_kind = item["kind"]
                payload = (
                    {"folder_ids": [item["id"]]}
                    if item_kind == "folder"
                    else {"selected_ids": [item["id"]]}
                )
                candidates.append(
                    (
                        _cloud_selection_id(
                            owner, account_id, "onedrive", item_kind, item["id"]
                        ),
                        item_kind,
                        item["name"],
                        payload,
                    )
                )
            self._persist_cloud_selections(owner, account_id, "onedrive", candidates)
            return {
                "account_id": account_id,
                "kind": kind,
                "enumeration_complete": True,
                "returned_count": len(candidates),
                "selections": [
                    {"selection_id": sid, "label": label, "kind": item_kind, **_cloud_preview_metadata(item)}
                    for (sid, item_kind, label, _), item in zip(candidates, items, strict=True)
                ],
            }
        if profile.provider == "gitlab":
            state, reason = self._profile_status(profile, principal)
            if state != "connected":
                raise AccountError(reason or "GitLab account requires reauthorization")
            token = self.credential_resolver(profile.credential_ref, principal)
            if not token:
                raise AccountError("GitLab account requires reauthorization")
            client = GitLabClient(
                token,
                principal={
                    "agent": principal.agent,
                    "deployment": principal.deployment,
                    "workspace": principal.workspace,
                },
            )
            kind = args.get("kind", "repositories")
            candidates = []
            if kind == "repositories":
                for repo in client.projects():
                    identity = repo["id"]
                    web_url = repo.get("web_url")
                    if not isinstance(web_url, str) or not web_url.startswith("https://gitlab.com/"):
                        web_url = None
                    fork = repo.get("upstream")
                    candidates.append(
                        (
                            _cloud_selection_id(
                                owner, account_id, "gitlab", "repository", identity
                            ),
                            "repository",
                            repo["name"],
                            {
                                "scope_review_version": 1,
                                "project": identity,
                                "host": "gitlab.com",
                                "repository": repo["name"],
                                "repository_url": web_url,
                                "is_fork": repo.get("is_fork") if type(repo.get("is_fork")) is bool else None,
                                "upstream": fork if isinstance(fork, str) else None,
                                "default_branch": repo.get("default_branch") if isinstance(repo.get("default_branch"), str) else None,
                            },
                        )
                    )
            elif kind == "branches":
                parent_id = args.get("repository_selection_id")
                with self.store._connection() as db:
                    parent = db.execute(
                        "SELECT selection_json FROM source_account_selections WHERE selection_id=? AND owner_key=? AND account_id=? AND provider='gitlab' AND kind='repository'",
                        (parent_id, owner, account_id),
                    ).fetchone()
                if not parent:
                    raise AccountError("GitLab project selection unavailable")
                parent_scope = json.loads(parent["selection_json"])
                project = parent_scope.get("project")
                for branch in client.branches(project):
                    name = branch["name"]
                    candidates.append(
                        (
                            _cloud_selection_id(
                                owner,
                                account_id,
                                "gitlab",
                                "branch",
                                project + "\x1f" + name,
                            ),
                            "branch",
                            name,
                            {
                                **parent_scope,
                                "ref": name,
                                "revision_id": branch.get("revision_id") if isinstance(branch.get("revision_id"), str) else None,
                                "is_default": branch.get("is_default") if type(branch.get("is_default")) is bool else (name == parent_scope.get("default_branch") if isinstance(parent_scope.get("default_branch"), str) else None),
                            },
                        )
                    )
            else:
                raise AccountError("unsupported GitLab source browse kind")
            if len(candidates) > 10000:
                raise AccountError("source selection limit exceeded")
            self._persist_cloud_selections(owner, account_id, "gitlab", candidates)
            return {
                "account_id": account_id,
                "kind": kind,
                "selections": [
                    {"selection_id": sid, "label": label, "kind": item_kind, **_scope_public_metadata(payload)}
                    for sid, item_kind, label, payload in candidates
                ],
            }
        if profile.provider != "github":
            raise AccountError(
                "provider browsing is unavailable; use configured source selections"
            )
        state, reason = self._profile_status(profile, principal)
        if state != "connected":
            raise AccountError(reason or "GitHub account requires reauthorization")
        if not profile.credential_ref:
            raise AccountError("GitHub account requires reauthorization")
        token = self.credential_resolver(profile.credential_ref, principal)
        if not token:
            raise AccountError("GitHub account requires reauthorization")
        client = GitHubClient(
            token,
            principal={
                "agent": principal.agent,
                "deployment": principal.deployment,
                "workspace": principal.workspace,
            },
        )
        kind = args.get("kind", "repositories")
        candidates = []
        if kind == "repositories":
            for repo in client.repositories():
                full = repo.get("full_name")
                if not isinstance(full, str) or full.count("/") != 1:
                    continue
                owner_name, repo_name = full.split("/", 1)
                sid = (
                    "sel:"
                    + hashlib.sha256(
                        f"{account_id}\x1frepo\x1f{full}".encode()
                    ).hexdigest()[:32]
                )
                default_branch = repo.get("default_branch")
                web_url = repo.get("html_url")
                if not isinstance(web_url, str) or not web_url.startswith("https://github.com/"):
                    web_url = None
                parent = repo.get("parent") if isinstance(repo.get("parent"), dict) else {}
                payload = {
                    "scope_review_version": 1,
                    "owner": owner_name,
                    "repo": repo_name,
                    "host": "github.com",
                    "repository": full,
                    "repository_url": web_url,
                    "is_fork": repo.get("fork") if type(repo.get("fork")) is bool else None,
                    "upstream": parent.get("full_name") if isinstance(parent.get("full_name"), str) else None,
                    "default_branch": default_branch if isinstance(default_branch, str) else None,
                }
                candidates.append((sid, "repository", full, payload))
        elif kind == "branches":
            repo_selection_id = args.get("repository_selection_id")
            with self.store._connection() as db:
                row = db.execute(
                    "SELECT selection_json FROM source_account_selections WHERE selection_id=? AND owner_key=? AND account_id=? AND kind='repository'",
                    (repo_selection_id, owner, account_id),
                ).fetchone()
            if not row:
                raise AccountError("repository selection unavailable")
            repo = json.loads(row["selection_json"])
            for branch in client.branches(repo["owner"], repo["repo"]):
                name = branch.get("name")
                if not isinstance(name, str) or not name or len(name) > 512:
                    continue
                sid = (
                    "sel:"
                    + hashlib.sha256(
                        f"{account_id}\x1fbranch\x1f{repo['owner']}/{repo['repo']}\x1f{name}".encode()
                    ).hexdigest()[:32]
                )
                sha = branch.get("commit", {}).get("sha") if isinstance(branch.get("commit"), dict) else None
                if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
                    sha = None
                payload = {
                    **repo,
                    "ref": name,
                    "revision_id": sha,
                    "is_default": name == repo.get("default_branch") if isinstance(repo.get("default_branch"), str) else None,
                }
                candidates.append((sid, "branch", name, payload))
        else:
            raise AccountError("unsupported GitHub source browse kind")
        if len(candidates) > 10000:
            raise AccountError("source selection limit exceeded")
        self._persist_cloud_selections(owner, account_id, profile.provider, candidates)
        return {
            "account_id": account_id,
            "kind": kind,
            "selections": [
                {"selection_id": sid, "label": label, "kind": item_kind, **_scope_public_metadata(payload)}
                for sid, item_kind, label, payload in candidates
            ],
        }

    def _persist_cloud_selections(self, owner, account_id, provider, candidates):
        """Upsert bounded cloud browse rows without crossing account ownership."""
        self._ensure_schema()
        now = self.clock()
        with self.store._connection(write=True) as db:
            for sid, item_kind, label, payload in candidates:
                db.execute(
                    "INSERT INTO source_account_selections(selection_id,owner_key,account_id,provider,kind,label,selection_json,created_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(selection_id) DO UPDATE SET label=excluded.label,selection_json=excluded.selection_json WHERE source_account_selections.owner_key=excluded.owner_key AND source_account_selections.account_id=excluded.account_id AND source_account_selections.provider=excluded.provider AND source_account_selections.kind=excluded.kind",
                    (
                        sid,
                        owner,
                        account_id,
                        provider,
                        item_kind,
                        label,
                        json.dumps(payload, sort_keys=True, separators=(",", ":")),
                        now,
                    ),
                )
                row = db.execute(
                    "SELECT owner_key,account_id,provider,kind FROM source_account_selections WHERE selection_id=?",
                    (sid,),
                ).fetchone()
                if (
                    not row
                    or row["owner_key"] != owner
                    or row["account_id"] != account_id
                    or row["provider"] != provider
                    or row["kind"] != item_kind
                ):
                    raise AccountError("source selection unavailable")
