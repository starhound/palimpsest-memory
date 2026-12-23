"""Deterministic, local source-code indexing for Palimpsest."""
import ast
import base64
import errno
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager
import secrets
import threading
from pathlib import Path

from palimpsest.domains.operations.sensitive_paths import (
    SECRET_BASENAMES,
    SECRET_NAME as _SECRET,
    SECRET_PATH_ENDINGS,
    SECRET_SUFFIXES as _SECRET_SUFFIXES,
    has_sensitive_extension,
    has_sensitive_name,
    is_environment_file,
)
from palimpsest.domains.operations.storage import execute_schema_script
from contracts.operations import ContractError

_EXCLUDED_PARTS = {"vendor", "node_modules", "dist", "build", "coverage", ".venv", "venv", "__pycache__"}
_GENERATED = re.compile(r"(^|/)(?:generated|gen)(?:/|$)|(?:\.min\.|\.map$)", re.I)
_EXCLUSION_POLICY_VERSION = "repository-exclusions-v1"
_EXCLUSION_REASONS = {
    "excluded_directory",
    "secret_path",
    "generated_path",
    "environment_file",
    "sensitive_extension",
}


def _exclusion_reason(rel):
    """Return a fixed policy category; callers must not echo excluded paths."""
    parts = set(Path(rel).parts)
    if parts & _EXCLUDED_PARTS:
        return "excluded_directory"
    if has_sensitive_name(rel):
        return "secret_path"
    if _GENERATED.search(rel):
        return "generated_path"
    if is_environment_file(rel):
        return "environment_file"
    if has_sensitive_extension(rel):
        return "sensitive_extension"
    return None


class SymbolCursorConflict(ContractError):
    status = 409
    code = 'cursor_invalid'


class RepositoryIngestionDeadlineExceeded(ContractError):
    """A cooperative repository-indexing budget expired before publication."""
    status = 408
    code = 'repository_ingestion_deadline_exceeded'

    def __init__(self, phase):
        allowed = {'git', 'inventory', 'source_read', 'parser', 'sql_or_validation'}
        if phase not in allowed:
            phase = 'sql_or_validation'
        self.phase = phase
        detail = (
            'git inventory deadline exceeded'
            if phase == 'inventory'
            else 'repository ingestion deadline exceeded'
        )
        super().__init__(f'{detail} during {phase}')


class OptionalParserRefusal(ContractError):
    """An isolated optional parser failed or exceeded its resource ceiling."""
    status = 503

    def __init__(self, outcome):
        self.outcome = outcome if outcome in {'parser_failed', 'parser_resource_limit'} else 'parser_failed'
        code = 'code_parser_resource_limit' if self.outcome == 'parser_resource_limit' else 'code_parser_failed'
        message = (
            'optional grammar parser reached a resource limit'
            if self.outcome == 'parser_resource_limit'
            else 'optional grammar parser failed'
        )
        super().__init__(message, code=code)


class ExclusionPolicyRefreshRequired(ContractError):
    status = 409
    code = "code_exclusion_policy_stale"

    def __init__(self):
        super().__init__(
            "repository exclusion policy requires an explicit code_refresh",
            code=self.code,
        )


class ExclusionPolicyChangedDuringIndex(ContractError):
    status = 409
    code = "code_exclusion_policy_changed"

    def __init__(self):
        super().__init__(
            "repository exclusion policy changed during indexing; retry explicit code_refresh",
            code=self.code,
        )


class _IngestionBudget:
    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        self.phase = 'git'

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

    def expired(self):
        return time.monotonic() >= self.deadline

    def check(self, phase=None):
        if phase is not None:
            self.phase = phase
        if self.expired():
            raise RepositoryIngestionDeadlineExceeded(self.phase)


def _utc_now():
    return datetime.now(timezone.utc)


def _next_index_timestamp(previous):
    """Return a stable-precision timestamp that advances on every refresh."""
    now = _utc_now()
    current = now.astimezone(timezone.utc).replace(
        microsecond=(now.microsecond // 1000) * 1000
    )
    if previous:
        prior = datetime.fromisoformat(previous.replace('Z', '+00:00'))
        if current <= prior:
            current = prior + timedelta(milliseconds=1)
    return current.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _encode_symbol_cursor(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _decode_symbol_cursor(cursor):
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
        raise SymbolCursorConflict('symbol cursor is invalid; restart search without a cursor')
    try:
        raw = base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4))
        payload = json.loads(raw)
    except (ValueError, UnicodeError, json.JSONDecodeError):
        raise SymbolCursorConflict('symbol cursor is invalid; restart search without a cursor') from None
    if not isinstance(payload, dict) or payload.get('version') != 'code-symbol-cursor-v1':
        raise SymbolCursorConflict('symbol cursor is invalid; restart search without a cursor')
    return payload

class CodeIndex:
    MAX_TRACKED_PATHS = 100_000
    MAX_TRACKED_BYTES = 16 * 1024 * 1024
    TRACKED_TIMEOUT = 30.0
    MAX_SOURCE_BYTES = 2_000_000
    MAX_UNTRACKED_PREVIEW_PAGE = 100
    MAX_UNTRACKED_SELECTION_PATHS = 100
    MAX_UNTRACKED_SELECTION_BYTES = 16 * 1024 * 1024
    MAX_UNTRACKED_PREVIEW_BYTES = 32 * 1024 * 1024
    MAX_UNTRACKED_PREVIEW_STATE_BYTES = 8 * 1024 * 1024
    MAX_UNTRACKED_PREVIEW_STATE_BYTES_PER_PRINCIPAL = 4 * 1024 * 1024
    MAX_UNTRACKED_PREVIEWS_PER_PRINCIPAL = 4
    MAX_UNTRACKED_PREVIEW_STATE_BYTES_GLOBAL = 16 * 1024 * 1024
    MAX_UNTRACKED_REVIEWED_PATHS = 10_000
    MAX_UNTRACKED_REVIEWED_PATH_BYTES = 2 * 1024 * 1024
    UNTRACKED_PREVIEW_TTL = 300.0
    MAX_UNTRACKED_PREVIEWS = 128
    UNTRACKED_PREVIEW_VERSION = "untracked-preview-v1"
    MAX_TYPESCRIPT_ALIAS_RECEIPT_BYTES = 1_048_576
    MAX_INDEX_METADATA_BYTES = 1_048_576
    REPOSITORY_UNREGISTER_PREVIEW_TTL = 300.0
    MAX_REPOSITORY_UNREGISTER_PREVIEWS = 64
    MAX_REPOSITORY_UNREGISTER_PREVIEWS_PER_PRINCIPAL = 4
    REPOSITORY_UNREGISTER_PREVIEW_ROWS = 50
    MAX_REPOSITORY_UNREGISTER_DIGEST_ROWS = 1_000_000
    # One cooperative wall-clock budget for Git, inventory, parsing boundaries
    # and the database transaction. Synchronous filesystem/parser calls cannot
    # be preempted; expiration is checked as soon as each such call returns.
    INGESTION_TIMEOUT = 60.0
    NATIVE_BACKEND = 'native'
    NATIVE_BACKEND_VERSION = 'native-ast-v1'
    def __init__(self, store, *, initialize=True):
        self.store = store
        self._untracked_previews = {}
        self._untracked_preview_lock = threading.Lock()
        self._unregister_previews = {}
        self._unregister_preview_lock = threading.Lock()
        self.read_only = bool(store.read_only or not initialize)
        if initialize:
            self._init_schema()
        else:
            with self._conn(write=False) as db:
                db.execute('SELECT id FROM code_repositories LIMIT 0')

    @contextmanager
    def _conn(self, write=None, budget=None):
        # Extension writes share Store locking and outer rollback ownership.
        if write is None:
            write = not self.read_only
        if self.read_only and write:
            raise PermissionError('read-only code index')
        if write:
            unit = (self.store.unit_of_work(deadline=budget.deadline)
                    if budget is not None else self.store.unit_of_work())
        else:
            unit = self.store.read_connection()
        try:
            with unit as db:
                if budget is None:
                    yield db
                    return
                budget.check('sql_or_validation')
                db.set_progress_handler(lambda: int(budget.expired()), 1000)
                try:
                    yield db
                    budget.check()
                finally:
                    # SQLite can interrupt VM work when its progress callback fires.
                    # Clear it before Store rolls the transaction back or commits.
                    db.set_progress_handler(None, 0)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if budget is not None and budget.expired() and any(
                reason in message for reason in ('interrupt', 'locked', 'busy')
            ):
                raise RepositoryIngestionDeadlineExceeded(budget.phase) from None
            raise

    def _init_schema(self):
        with self._conn() as db:
            execute_schema_script(db, """
            CREATE TABLE IF NOT EXISTS code_upstream_backends (
                repository_id INTEGER PRIMARY KEY, backend TEXT NOT NULL,
                version TEXT NOT NULL, snapshot TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS code_upstream_symbols (
                repository_id INTEGER NOT NULL, external_id TEXT NOT NULL,
                symbol_id INTEGER NOT NULL, PRIMARY KEY(repository_id,external_id)
            );
            CREATE TABLE IF NOT EXISTS code_repositories (
                id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                revision TEXT, branch TEXT, last_indexed TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );
            CREATE TABLE IF NOT EXISTS code_repository_scopes (
                repository_id INTEGER NOT NULL, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                PRIMARY KEY(repository_id,namespace,workspace)
            );
            CREATE TABLE IF NOT EXISTS code_files (
                id INTEGER PRIMARY KEY, repository_id INTEGER NOT NULL, path TEXT NOT NULL,
                hash TEXT NOT NULL, size INTEGER NOT NULL, language TEXT, revision TEXT,
                indexed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                UNIQUE(repository_id,path)
            );
            CREATE TABLE IF NOT EXISTS code_symbols (
                id INTEGER PRIMARY KEY, repository_id INTEGER NOT NULL, file_id INTEGER NOT NULL,
                name TEXT NOT NULL, qualified_name TEXT NOT NULL, kind TEXT NOT NULL,
                line INTEGER NOT NULL, end_line INTEGER NOT NULL, signature TEXT
            );
            CREATE TABLE IF NOT EXISTS code_edges (
                id INTEGER PRIMARY KEY, repository_id INTEGER NOT NULL, source_symbol_id INTEGER,
                target_name TEXT NOT NULL, kind TEXT NOT NULL, file_id INTEGER NOT NULL, line INTEGER NOT NULL,
                resolved_symbol_id INTEGER, resolution TEXT NOT NULL DEFAULT 'unresolved', precision REAL NOT NULL DEFAULT 0.0
            );
            CREATE INDEX IF NOT EXISTS code_symbols_name ON code_symbols(repository_id,name);
            CREATE INDEX IF NOT EXISTS code_edges_target ON code_edges(repository_id,target_name);
            CREATE TABLE IF NOT EXISTS code_memory_links (
                id INTEGER PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                memory_id TEXT NOT NULL, repository_id INTEGER NOT NULL, file_id INTEGER NOT NULL,
                path TEXT NOT NULL, line INTEGER NOT NULL, revision TEXT NOT NULL,
                content_hash TEXT NOT NULL, relation TEXT NOT NULL DEFAULT 'supports',
                agent TEXT NOT NULL, deployment TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'grounded', invalidated_at TEXT, invalidation_reason TEXT,
                UNIQUE(namespace,workspace,memory_id,repository_id,path,line,relation)
            );
            """)
            for statement in ("ALTER TABLE code_memory_links ADD COLUMN status TEXT NOT NULL DEFAULT 'grounded'", "ALTER TABLE code_memory_links ADD COLUMN invalidated_at TEXT", "ALTER TABLE code_memory_links ADD COLUMN invalidation_reason TEXT", "ALTER TABLE code_edges ADD COLUMN resolved_symbol_id INTEGER", "ALTER TABLE code_edges ADD COLUMN resolution TEXT NOT NULL DEFAULT 'unresolved'", "ALTER TABLE code_edges ADD COLUMN precision REAL NOT NULL DEFAULT 0.0"):
                try: db.execute(statement)
                except sqlite3.OperationalError: pass
        from .coding_search import schema
        with self._conn() as db: schema(db)

    def _git(self, path, *args, budget=None):
        # Local metadata reads always use the isolated Git environment so
        # ambient GIT_DIR/GIT_WORK_TREE or user configuration cannot redirect
        # which repository the index resolves or inventories.
        from .git_inventory import isolated_git_environment
        env = isolated_git_environment()
        if budget is None:
            return subprocess.check_output(["git", "-C", path, *args], stderr=subprocess.DEVNULL, text=True, env=env).strip()
        budget.check('git')
        try:
            result = subprocess.check_output(
                ["git", "-C", path, *args], stderr=subprocess.DEVNULL,
                text=True, timeout=budget.remaining(), env=env,
            ).strip()
        except subprocess.TimeoutExpired:
            raise RepositoryIngestionDeadlineExceeded('git') from None
        budget.check('git')
        return result

    def _repo(self, path, budget=None):
        root = self._git(path, "rev-parse", "--show-toplevel", budget=budget)
        revision = self._git(root, "rev-parse", "HEAD", budget=budget)
        try:
            branch = self._git(root, "symbolic-ref", "--short", "HEAD", budget=budget)
        except subprocess.CalledProcessError:
            if budget is not None:
                budget.check('git')
            branch = "DETACHED"
        return os.path.realpath(root), revision, branch

    SCOPE_PREVIEW_TIMEOUT = 30.0
    SCOPE_PREVIEW_MAX_FILES = 128
    SCOPE_PREVIEW_MAX_BYTES = 8 * 1024 * 1024

    @classmethod
    def filesystem_scope_preview(cls, path):
        """Run only the filesystem preview without opening or bootstrapping SQLite."""
        preview = cls.__new__(cls)
        return preview.scope_preview(path)

    def _preview_git_value(self, root, *args, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        from .git_inventory import git_metadata
        return git_metadata(root, args, max_bytes=16384, timeout=remaining).strip()

    def _preview_repository(self, path, deadline):
        root = self._preview_git_value(path, "rev-parse", "--show-toplevel", deadline=deadline)
        root = os.path.realpath(root)
        revision = self._preview_git_value(root, "rev-parse", "HEAD", deadline=deadline)
        return root, revision

    def _preview_file_metadata(self, root, rel):
        """Inspect a candidate through no-follow directory handles, without reading it."""
        root_path, relative = Path(root), Path(rel)
        if not root_path.is_absolute() or relative.is_absolute() or ".." in relative.parts:
            return "unreadable", None
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            with ExitStack() as handles:
                directory = os.open(root_path.anchor, flags)
                handles.callback(os.close, directory)
                for part in (*root_path.parts[1:], *relative.parts[:-1]):
                    directory = os.open(part, flags, dir_fd=directory)
                    handles.callback(os.close, directory)
                entry = os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
        except OSError as exc:
            return ("symlink" if exc.errno == errno.ELOOP else "unreadable"), None
        if stat.S_ISLNK(entry.st_mode):
            return "symlink", None
        if not stat.S_ISREG(entry.st_mode):
            return "unreadable", None
        return "regular", entry.st_size

    def scope_preview(self, path):
        """Report bounded aggregate ingestion scope without touching the index DB."""
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ContractError("repository path is invalid", code="invalid_repository_path")
        deadline = time.monotonic() + self.SCOPE_PREVIEW_TIMEOUT
        outcome_names = ("readable", "oversized", "symlink", "unreadable",
                         "unsupported_content", "uninspected_byte_budget")
        outcomes = dict.fromkeys(outcome_names, 0)
        excluded = {}
        result = {
            "version": "code-scope-preview-v1",
            "status": "unavailable",
            "revision": None,
            "revision_stable": None,
            "inventory_complete": False,
            "counts": {
                "tracked_paths": None,
                "excluded_by_reason": excluded,
                "eligible_by_language": None,
                "unsupported_language": None,
                "probed_files": 0,
                "file_outcomes": outcomes,
                "unassessed_eligible": None,
                "bytes_read": 0,
                "probe_bytes_charged": 0,
            },
            "limits": {
                "tracked_paths": self.MAX_TRACKED_PATHS,
                "tracked_bytes": self.MAX_TRACKED_BYTES,
                "inventory_seconds": self.TRACKED_TIMEOUT,
                "preview_seconds": self.SCOPE_PREVIEW_TIMEOUT,
                "file_probes": self.SCOPE_PREVIEW_MAX_FILES,
                "probe_bytes": self.SCOPE_PREVIEW_MAX_BYTES,
                "file_bytes": 2_000_000,
            },
            "reason": "repository_unavailable",
        }
        try:
            root, revision = self._preview_repository(path, deadline)
        except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired, TimeoutError):
            if time.monotonic() >= deadline:
                result["reason"] = "preview_deadline_exceeded"
            return result
        result["revision"] = revision
        try:
            from .git_inventory import tracked_paths
            tracked = tracked_paths(
                root, self.MAX_TRACKED_PATHS, self.MAX_TRACKED_BYTES,
                min(self.TRACKED_TIMEOUT, max(0.001, deadline - time.monotonic())),
                isolated=True,
            )
        except (OSError, ValueError, subprocess.CalledProcessError):
            result["reason"] = (
                "preview_deadline_exceeded" if time.monotonic() >= deadline
                else "tracked_inventory_unavailable"
            )
            return result

        candidates = []
        unsupported_language = 0
        for rel in tracked:
            reason = _exclusion_reason(rel)
            if reason:
                excluded[reason] = excluded.get(reason, 0) + 1
            elif self._language(rel) is None:
                unsupported_language += 1
            else:
                candidates.append(rel)
        result["counts"].update({
            "tracked_paths": len(tracked),
            "eligible_by_language": len(candidates),
            "unsupported_language": unsupported_language,
        })
        remaining_bytes = self.SCOPE_PREVIEW_MAX_BYTES
        for rel in candidates[:self.SCOPE_PREVIEW_MAX_FILES]:
            if time.monotonic() >= deadline:
                break
            category, size = self._preview_file_metadata(root, rel)
            if category != "regular":
                outcomes[category] += 1
            elif size > 2_000_000:
                outcomes["oversized"] += 1
            elif size + 1 > remaining_bytes:
                outcomes["uninspected_byte_budget"] += 1
            else:
                read_limit = min(2_000_000, remaining_bytes - 1)
                data = self._read_source(root, rel, max_bytes=read_limit)
                if data is None:
                    outcomes["unreadable"] += 1
                    charge = read_limit + 1
                else:
                    result["counts"]["bytes_read"] += len(data)
                    charge = len(data)
                    outcomes["readable" if self._safe_text(data) is not None
                             else "unsupported_content"] += 1
                result["counts"]["probe_bytes_charged"] += charge
                remaining_bytes -= charge
            result["counts"]["probed_files"] += 1

        unassessed = len(candidates) - result["counts"]["probed_files"]
        result["counts"]["unassessed_eligible"] = unassessed
        try:
            _end_root, end_revision = self._preview_repository(root, deadline)
            result["revision_stable"] = end_revision == revision
        except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired, TimeoutError):
            result["reason"] = "revision_recheck_unavailable"
        result["inventory_complete"] = result["revision_stable"] is True
        if result["revision_stable"] is False:
            result["reason"] = "repository_revision_changed"
        elif result["revision_stable"] is None:
            if result["reason"] == "repository_unavailable":
                result["reason"] = "revision_recheck_unavailable"
        elif unassessed or outcomes["uninspected_byte_budget"]:
            result["reason"] = "file_assessment_bounded"
        else:
            result["status"] = "complete"
            result["reason"] = None
        if result["status"] != "complete":
            result["status"] = "partial" if result["counts"]["tracked_paths"] is not None else "unavailable"
        return result

    def _tracked(self, root, budget=None):
        return self._tracked_inventory(root, budget)[0]

    @staticmethod
    def _exclusion_policy_receipt():
        policy = {
            "version": _EXCLUSION_POLICY_VERSION,
            "inventory_scope": "tracked_git_paths",
            "path_policy": "git-ls-files-nul-relative-posix-no-dotdot-no-symlinks-regular-files-v1",
            "excluded_parts": sorted(_EXCLUDED_PARTS),
            "secret_pattern": _SECRET.pattern,
            "secret_pattern_flags": _SECRET.flags,
            "secret_basenames": sorted(SECRET_BASENAMES),
            "secret_path_endings": sorted(SECRET_PATH_ENDINGS),
            "generated_pattern": _GENERATED.pattern,
            "generated_pattern_flags": _GENERATED.flags,
            "environment_file_prefix": ".env",
            "sensitive_extensions": sorted(_SECRET_SUFFIXES),
            "max_source_bytes": 2_000_000,
            "safe_text_policy": "utf8-no-nul-in-first-8192-and-at-most-4-low-controls-in-first-8192-v1",
            "tracked_path_limit": 100_000,
            "tracked_inventory_byte_limit": 16 * 1024 * 1024,
        }
        fingerprint = hashlib.sha256(
            json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {"version": _EXCLUSION_POLICY_VERSION, "fingerprint": fingerprint}

    @staticmethod
    def _valid_exclusion_coverage(value):
        if not isinstance(value, dict):
            return False
        fingerprint = value.get("fingerprint")
        if (
            value.get("version") != _EXCLUSION_POLICY_VERSION
            or not isinstance(fingerprint, str)
            or len(fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in fingerprint)
        ):
            return False
        count_keys = (
            "tracked_path_count",
            "policy_eligible_path_count",
            "excluded_path_count",
            "indexed_path_count",
            "unavailable_path_count",
        )
        if value.get("inventory_scope") != "tracked_git_paths" or any(
            type(value.get(key)) is not int or value[key] < 0 for key in count_keys
        ):
            return False
        excluded = value.get("excluded_path_counts")
        if (
            not isinstance(excluded, dict)
            or any(
                key not in _EXCLUSION_REASONS
                or type(count) is not int
                or count < 0
                for key, count in excluded.items()
            )
        ):
            return False
        if type(value.get("partial")) is not bool:
            return False
        # Legacy receipts omit this diagnostic. Present counts are never
        # inferred: validate the fixed wire labels and complete accounting.
        if "unavailable_path_counts" in value:
            unavailable = value["unavailable_path_counts"]
            if (not isinstance(unavailable, dict)
                    or any(key not in {"unreadable_or_oversize", "unsafe_text"}
                           or type(count) is not int or count <= 0
                           for key, count in unavailable.items())
                    or sum(unavailable.values()) != value["unavailable_path_count"]):
                return False
        return (
            value["tracked_path_count"]
            == value["policy_eligible_path_count"] + value["excluded_path_count"]
            and value["excluded_path_count"] == sum(excluded.values())
            and value["policy_eligible_path_count"]
            == value["indexed_path_count"] + value["unavailable_path_count"]
            and value["partial"]
            == bool(value["excluded_path_count"] or value["unavailable_path_count"])
        )

    def _exclusion_policy_status(self, snapshot):
        current = self._exclusion_policy_receipt()
        try:
            manifest = json.loads(snapshot) if snapshot else None
        except (ValueError, TypeError, RecursionError):
            manifest = None
        if not isinstance(manifest, dict) or manifest.get("version") != "parser-cache-v1":
            recorded = None
            malformed_manifest = snapshot is not None
        else:
            recorded = manifest.get("exclusion_policy")
            malformed_manifest = False
        coverage = None
        if self._valid_exclusion_coverage(recorded):
            coverage_keys = (
                "version",
                "fingerprint",
                "inventory_scope",
                "tracked_path_count",
                "policy_eligible_path_count",
                "indexed_path_count",
                "unavailable_path_count",
                "excluded_path_count",
                "excluded_path_counts",
                "partial",
            )
            coverage = {key: recorded[key] for key in coverage_keys}
            if "unavailable_path_counts" in recorded:
                coverage["unavailable_path_counts"] = dict(recorded["unavailable_path_counts"])
            required = recorded["fingerprint"] != current["fingerprint"]
            reason = "exclusion_policy_changed" if required else None
        else:
            required = True
            reason = (
                "exclusion_policy_unknown"
                if malformed_manifest or recorded is not None
                else "policy_receipt_missing"
            )
        return {
            **current,
            "refresh_required": required,
            "refresh_reason": reason,
            "indexed_coverage": coverage,
        }

    def _exclusion_policy_status_from_sql(self, manifest_version, recorded, valid):
        current = self._exclusion_policy_receipt()
        if not valid or manifest_version != "parser-cache-v1":
            recorded = None
            malformed_manifest = bool(valid is False)
        else:
            malformed_manifest = False
            if isinstance(recorded, str):
                try:
                    recorded = json.loads(recorded)
                except (ValueError, TypeError, RecursionError):
                    recorded = None
                    malformed_manifest = True
        coverage = None
        if self._valid_exclusion_coverage(recorded):
            coverage = {
                key: recorded[key]
                for key in (
                    "version",
                    "fingerprint",
                    "inventory_scope",
                    "tracked_path_count",
                    "policy_eligible_path_count",
                    "indexed_path_count",
                    "unavailable_path_count",
                    "excluded_path_count",
                    "excluded_path_counts",
                    "partial",
                )
            }
            if "unavailable_path_counts" in recorded:
                coverage["unavailable_path_counts"] = dict(recorded["unavailable_path_counts"])
            required = recorded["fingerprint"] != current["fingerprint"]
            reason = "exclusion_policy_changed" if required else None
        else:
            required = True
            reason = (
                "exclusion_policy_unknown"
                if malformed_manifest or recorded is not None
                else "policy_receipt_missing"
            )
        return {
            **current,
            "refresh_required": required,
            "refresh_reason": reason,
            "indexed_coverage": coverage,
        }

    @staticmethod
    def _snapshot_policy_sql(alias="b"):
        return f'''CASE WHEN json_valid({alias}.snapshot)
                    THEN json_extract({alias}.snapshot,'$.version') END manifest_version,
            CASE WHEN json_valid({alias}.snapshot)
                    THEN json_extract({alias}.snapshot,'$.exclusion_policy') END exclusion_policy,
            CASE WHEN {alias}.snapshot IS NOT NULL AND json_valid({alias}.snapshot)=0
                    THEN 0 ELSE 1 END snapshot_json_valid'''

    def _require_current_exclusion_policy(self, snapshot):
        if self._exclusion_policy_status(snapshot)["refresh_required"]:
            raise ExclusionPolicyRefreshRequired()

    def _tracked_inventory(self, root, budget=None):
        from .git_inventory import tracked_paths
        eligible = []
        excluded = {}
        timeout = self.TRACKED_TIMEOUT
        if budget is not None:
            budget.check('inventory')
            timeout = min(timeout, budget.remaining())
            if timeout <= 0:
                raise RepositoryIngestionDeadlineExceeded('inventory')
        try:
            paths = tracked_paths(
                root, self.MAX_TRACKED_PATHS, self.MAX_TRACKED_BYTES, timeout,
                isolated=True,
            )
        except ValueError as exc:
            if 'git inventory deadline exceeded' in str(exc):
                raise RepositoryIngestionDeadlineExceeded('inventory') from None
            raise
        if budget is not None:
            budget.check('inventory')
        for rel in paths:
            if budget is not None:
                budget.check('inventory')
            reason = _exclusion_reason(rel)
            if reason:
                excluded[reason] = excluded.get(reason, 0) + 1
            else:
                eligible.append(rel)
        coverage = {
            **self._exclusion_policy_receipt(),
            "inventory_scope": "tracked_git_paths",
            "tracked_path_count": len(paths),
            "policy_eligible_path_count": len(eligible),
            "excluded_path_count": len(paths) - len(eligible),
            "excluded_path_counts": dict(sorted(excluded.items())),
            "indexed_path_count": 0,
            "unavailable_path_count": 0,
            "partial": bool(excluded),
        }
        return sorted(eligible), coverage

    def _untracked_policy_receipt(self):
        policy = {
            "version": self.UNTRACKED_PREVIEW_VERSION,
            "git_scope": "ls-files-others-exclude-standard-v1",
            "exclusion_policy_fingerprint": self._exclusion_policy_receipt()["fingerprint"],
            "max_paths": self.MAX_TRACKED_PATHS,
            "max_inventory_bytes": self.MAX_TRACKED_BYTES,
            "max_source_bytes": self.MAX_SOURCE_BYTES,
            "selection_path_limit": self.MAX_UNTRACKED_SELECTION_PATHS,
            "selection_byte_limit": self.MAX_UNTRACKED_SELECTION_BYTES,
            "preview_byte_limit": self.MAX_UNTRACKED_PREVIEW_BYTES,
            "path_confinement": "relative-no-dotdot-no-symlinks-regular-files-v1",
        }
        fingerprint = hashlib.sha256(
            json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {"version": self.UNTRACKED_PREVIEW_VERSION, "fingerprint": fingerprint}

    @staticmethod
    def _principal_binding(principal, namespace, workspace):
        fields = ("principal_id", "agent", "deployment", "workspace", "role")
        identity = {key: getattr(principal, key, None) for key in fields}
        if principal is None:
            identity = {key: None for key in fields}
        return {
            "scope": {"namespace": namespace, "workspace": workspace},
            "principal": identity,
        }

    def _untracked_inventory(self, root, budget=None, deadline=None):
        from .git_inventory import untracked_paths

        if budget is None and deadline is None:
            deadline = time.monotonic() + self.TRACKED_TIMEOUT
        timeout = self.TRACKED_TIMEOUT
        if budget is not None:
            budget.check("inventory")
            timeout = min(timeout, budget.remaining())
            if timeout <= 0:
                raise RepositoryIngestionDeadlineExceeded("inventory")
        else:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("untracked preview deadline exceeded")
        try:
            paths = untracked_paths(
                root, self.MAX_TRACKED_PATHS, self.MAX_TRACKED_BYTES, timeout,
                isolated=True,
            )
        except ValueError as exc:
            if "git inventory deadline exceeded" in str(exc):
                raise RepositoryIngestionDeadlineExceeded("inventory") from None
            raise
        eligible = []
        excluded = {}
        total_bytes = 0
        for rel in paths:
            if budget is not None:
                budget.check("inventory")
            elif time.monotonic() >= deadline:
                raise TimeoutError("untracked preview deadline exceeded")
            relative = Path(rel)
            reason = _exclusion_reason(rel)
            if (
                reason is None
                and (not rel or relative.is_absolute() or ".." in relative.parts
                     or any(0xDC80 <= ord(char) <= 0xDCFF for char in rel))
            ):
                reason = "unsafe_path"
            if reason:
                excluded[reason] = excluded.get(reason, 0) + 1
                continue
            if budget is not None:
                budget.check("source_read")
            file_kind, source_size = self._preview_file_metadata(root, rel)
            if file_kind != "regular" or source_size > self.MAX_SOURCE_BYTES:
                reason = "unreadable_or_oversize"
                excluded[reason] = excluded.get(reason, 0) + 1
                continue
            data = self._read_source(root, rel, max_bytes=self.MAX_SOURCE_BYTES)
            if budget is not None:
                budget.check("source_read")
            elif time.monotonic() >= deadline:
                raise TimeoutError("untracked preview deadline exceeded")
            if data is None:
                reason = "unreadable_or_oversize"
            else:
                total_bytes += len(data)
                if total_bytes > self.MAX_UNTRACKED_PREVIEW_BYTES:
                    raise ValueError("untracked preview source byte limit exceeded; select a smaller repository scope")
                if self._safe_text(data) is None:
                    reason = "unsafe_text"
                else:
                    eligible.append({
                        "path": rel,
                        "size": len(data),
                        "content_hash": hashlib.sha256(data).hexdigest(),
                    })
                    continue
            excluded[reason] = excluded.get(reason, 0) + 1
        eligible.sort(key=lambda item: item["path"])
        return eligible, dict(sorted(excluded.items()))

    @classmethod
    def filesystem_untracked_preview(cls, path):
        """Return an informational untracked-path listing without opening SQLite."""
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ContractError("repository path is invalid", code="invalid_repository_path")
        preview = cls.__new__(cls)
        deadline = time.monotonic() + cls.TRACKED_TIMEOUT
        root, revision = preview._preview_repository(path, deadline)
        try:
            branch = preview._preview_git_value(root, "symbolic-ref", "--short", "HEAD", deadline=deadline)
        except subprocess.CalledProcessError:
            branch = "DETACHED"
        eligible, excluded = preview._untracked_inventory(root, deadline=deadline)
        return {
            "version": cls.UNTRACKED_PREVIEW_VERSION,
            "repository": root,
            "revision": revision,
            "branch": branch,
            "policy_fingerprint": preview._untracked_policy_receipt()["fingerprint"],
            "eligible_count": len(eligible),
            "eligible_paths": [
                {"path": item["path"], "size": item["size"]} for item in eligible
            ],
            "excluded_counts": excluded,
            "complete": True,
            "read_only": True,
            "authorization": "informational_only",
        }

    def _require_scoped_repository(self, root):
        with self._conn(write=False) as db:
            row = db.execute(
                """SELECT 1 FROM code_repositories r JOIN code_repository_scopes s
                   ON s.repository_id=r.id WHERE r.path=? AND s.namespace=? AND s.workspace=?""",
                (os.path.realpath(root), self.store.namespace, self.store.workspace),
            ).fetchone()
        if row is None:
            raise ValueError("repository must be explicitly indexed in this service scope")

    def _unregister_snapshot(self, root, revision, branch):
        """Read a bounded preview plus a streaming digest of the exact index state."""
        namespace, workspace = self.store.namespace, self.store.workspace
        with self._conn(write=False) as db:
            repo = db.execute(
                "SELECT id,path,revision,branch,last_indexed FROM code_repositories WHERE path=?",
                (root,),
            ).fetchone()
            if repo is None:
                raise ValueError("repository is not indexed in this service scope")
            rid = repo["id"]
            scopes = [tuple(row) for row in db.execute(
                "SELECT namespace,workspace FROM code_repository_scopes WHERE repository_id=? "
                "ORDER BY namespace,workspace", (rid,)
            )]
            scope = (namespace, workspace)
            if scope not in scopes:
                raise ValueError("repository is not indexed in this service scope")
            scope_count = len(scopes)
            link_scope = "namespace=? AND workspace=?" if scope_count > 1 else "1=1"
            link_args = (rid, namespace, workspace) if scope_count > 1 else (rid,)
            counts = {
                "files": db.execute("SELECT count(*) FROM code_files WHERE repository_id=?", (rid,)).fetchone()[0],
                "symbols": db.execute("SELECT count(*) FROM code_symbols WHERE repository_id=?", (rid,)).fetchone()[0],
                "edges": db.execute("SELECT count(*) FROM code_edges WHERE repository_id=?", (rid,)).fetchone()[0],
                "context_documents": db.execute("SELECT count(*) FROM code_context_documents WHERE repository_id=?", (rid,)).fetchone()[0],
                "context_postings": db.execute("SELECT count(*) FROM code_context_postings WHERE repository_id=?", (rid,)).fetchone()[0],
                "upstream_symbols": db.execute("SELECT count(*) FROM code_upstream_symbols WHERE repository_id=?", (rid,)).fetchone()[0],
                "upstream_backends": db.execute("SELECT count(*) FROM code_upstream_backends WHERE repository_id=?", (rid,)).fetchone()[0],
                "code_memory_links": db.execute(
                    f"SELECT count(*) FROM code_memory_links WHERE repository_id=? AND {link_scope}", link_args
                ).fetchone()[0],
            }
            if sum(counts.values()) > self.MAX_REPOSITORY_UNREGISTER_DIGEST_ROWS:
                raise ValueError("repository unregister preview exceeds bounded row inventory; inspect or refresh the index first")
            oversized_snapshot = db.execute(
                "SELECT 1 FROM code_upstream_backends WHERE repository_id=? "
                "AND length(CAST(snapshot AS BLOB))>? LIMIT 1",
                (rid, self.MAX_INDEX_METADATA_BYTES),
            ).fetchone()
            if oversized_snapshot:
                raise ValueError("repository index metadata is too large to preview safely")
            file_rows = [dict(row) for row in db.execute(
                "SELECT id,path,hash,size,language,revision FROM code_files WHERE repository_id=? "
                "ORDER BY path COLLATE BINARY LIMIT ?", (rid, self.REPOSITORY_UNREGISTER_PREVIEW_ROWS)
            )]
            symbol_rows = [dict(row) for row in db.execute(
                "SELECT s.id,f.path,substr(s.name,1,256) name,s.kind,s.line FROM code_symbols s "
                "JOIN code_files f ON f.id=s.file_id WHERE s.repository_id=? "
                "ORDER BY f.path COLLATE BINARY,s.line,s.id LIMIT ?",
                (rid, self.REPOSITORY_UNREGISTER_PREVIEW_ROWS),
            )]
            edge_rows = [dict(row) for row in db.execute(
                "SELECT e.id,f.path,substr(e.target_name,1,256) target_name,e.kind,e.line "
                "FROM code_edges e JOIN code_files f ON f.id=e.file_id WHERE e.repository_id=? "
                "ORDER BY f.path COLLATE BINARY,e.line,e.id LIMIT ?",
                (rid, self.REPOSITORY_UNREGISTER_PREVIEW_ROWS),
            )]
            link_rows = [dict(row) for row in db.execute(
                f"SELECT id,path,line,revision,content_hash,status FROM code_memory_links "
                f"WHERE repository_id=? AND {link_scope} ORDER BY id LIMIT ?",
                (*link_args, self.REPOSITORY_UNREGISTER_PREVIEW_ROWS),
            )]
            digest = hashlib.sha256()
            for label, query, args in (
                ("scopes", "SELECT namespace,workspace FROM code_repository_scopes WHERE repository_id=? ORDER BY namespace,workspace", (rid,)),
                ("files", "SELECT id,path,hash,size,language,revision FROM code_files WHERE repository_id=? ORDER BY path COLLATE BINARY", (rid,)),
                ("symbols", "SELECT id,file_id,name,qualified_name,kind,line,end_line,signature FROM code_symbols WHERE repository_id=? ORDER BY id", (rid,)),
                ("edges", "SELECT id,source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision FROM code_edges WHERE repository_id=? ORDER BY id", (rid,)),
                ("context_documents", "SELECT symbol_id,repository_id,fingerprint,names,path_terms,body_terms,identifiers FROM code_context_documents WHERE repository_id=? ORDER BY symbol_id", (rid,)),
                ("context_postings", "SELECT repository_id,symbol_id,term,field FROM code_context_postings WHERE repository_id=? ORDER BY symbol_id,term,field", (rid,)),
                ("upstream_symbols", "SELECT repository_id,external_id,symbol_id FROM code_upstream_symbols WHERE repository_id=? ORDER BY external_id", (rid,)),
                ("upstream_backends", "SELECT repository_id,backend,version,snapshot FROM code_upstream_backends WHERE repository_id=? ORDER BY repository_id", (rid,)),
                ("links", f"SELECT id,namespace,workspace,memory_id,file_id,path,line,revision,content_hash,relation,status,invalidated_at,invalidation_reason FROM code_memory_links WHERE repository_id=? AND {link_scope} ORDER BY id", link_args),
            ):
                digest.update(label.encode("ascii") + b"\0")
                for row in db.execute(query, args):
                    digest.update(json.dumps(list(row), ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
            commitment = {
                "version": "repository-unregister-preview-v1",
                "repository_id": rid,
                "repository": root,
                "indexed_revision": repo["revision"],
                "indexed_branch": repo["branch"],
                "current_revision": revision,
                "current_branch": branch,
                "last_indexed": repo["last_indexed"],
                "scope": {"namespace": namespace, "workspace": workspace},
                "scope_count": scope_count,
                "counts": counts,
                "rows_sha256": digest.hexdigest(),
            }
            return commitment, file_rows, symbol_rows, edge_rows, link_rows

    def preview_unregister_repository(self, path, principal=None):
        """Show the caller-scope impact and mint a bounded, one-use confirmation."""
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ValueError("path must be a bounded repository path")
        root, revision, branch = self._repo(path)
        commitment, files, symbols, edges, links = self._unregister_snapshot(root, revision, branch)
        binding = self._principal_binding(principal, self.store.namespace, self.store.workspace)
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        record = {"created_at": now, "expires_at": now + self.REPOSITORY_UNREGISTER_PREVIEW_TTL,
                  "commitment": commitment, "binding": binding}
        with self._unregister_preview_lock:
            for stale, item in list(self._unregister_previews.items()):
                if item["expires_at"] <= now:
                    del self._unregister_previews[stale]
            principal_tokens = [key for key, item in self._unregister_previews.items()
                                if item["binding"] == binding]
            while len(principal_tokens) >= self.MAX_REPOSITORY_UNREGISTER_PREVIEWS_PER_PRINCIPAL:
                oldest = min(principal_tokens, key=lambda key: self._unregister_previews[key]["created_at"])
                del self._unregister_previews[oldest]
                principal_tokens.remove(oldest)
            while len(self._unregister_previews) >= self.MAX_REPOSITORY_UNREGISTER_PREVIEWS:
                oldest = min(self._unregister_previews,
                             key=lambda key: self._unregister_previews[key]["created_at"])
                del self._unregister_previews[oldest]
            self._unregister_previews[token] = record
        shared = commitment["scope_count"] > 1
        return {
            "version": commitment["version"],
            "repository": root,
            "repository_revision": revision,
            "scope": commitment["scope"],
            "shared_repository_scopes": commitment["scope_count"],
            "action": "detach_scope_keep_shared_index" if shared else "remove_last_scope_index_keep_citations",
            "index_counts": {key: value for key, value in commitment["counts"].items()
                             if key != "code_memory_links"},
            "code_memory_links": commitment["counts"]["code_memory_links"],
            "file_examples": files,
            "symbol_examples": symbols,
            "edge_examples": edges,
            "code_memory_link_examples": links,
            "examples_truncated": any((
                commitment["counts"]["files"] > len(files),
                commitment["counts"]["symbols"] > len(symbols),
                commitment["counts"]["edges"] > len(edges),
                commitment["counts"]["code_memory_links"] > len(links),
            )),
            "preview_token": token,
            "expires_in_seconds": self.REPOSITORY_UNREGISTER_PREVIEW_TTL,
            "read_only": True,
            "durable_memories_touched": False,
        }

    def unregister_repository(self, path, preview_token, confirm, principal=None):
        """Unregister only after an exact, principal-bound preview is confirmed."""
        if confirm is not True:
            raise ValueError("explicit confirm=true is required")
        if not isinstance(preview_token, str) or not 40 <= len(preview_token) <= 128:
            raise ValueError("a current repository unregister preview token is required")
        with self._unregister_preview_lock:
            record = self._unregister_previews.pop(preview_token, None)
        if record is None:
            raise ValueError("repository unregister preview is unavailable, expired, or already used")
        binding = self._principal_binding(principal, self.store.namespace, self.store.workspace)
        if record["expires_at"] <= time.monotonic() or record["binding"] != binding:
            raise ValueError("repository unregister preview is unavailable, expired, or belongs to another principal")
        root, revision, branch = self._repo(path)
        expected = record["commitment"]
        if root != expected["repository"] or revision != expected["current_revision"] or branch != expected["current_branch"]:
            raise ValueError("repository revision changed after preview; preview again")
        with self._conn() as db:
            current, _files, _symbols, _edges, _links = self._unregister_snapshot(root, revision, branch)
            if current != expected:
                raise ValueError("repository index or scope changed after preview; preview again")
            rid = expected["repository_id"]
            scope = expected["scope"]
            now = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
            db.execute(
                f"UPDATE code_memory_links SET status='invalidated', invalidated_at={now}, "
                "invalidation_reason='repository_unregistered' WHERE repository_id=? "
                "AND namespace=? AND workspace=? AND status<>'invalidated'",
                (rid, scope["namespace"], scope["workspace"]),
            )
            db.execute("DELETE FROM code_repository_scopes WHERE repository_id=? AND namespace=? AND workspace=?",
                       (rid, scope["namespace"], scope["workspace"]))
            removed = expected["scope_count"] == 1
            if removed:
                db.execute("DELETE FROM code_edges WHERE repository_id=?", (rid,))
                db.execute("DELETE FROM code_symbols WHERE repository_id=?", (rid,))
                db.execute("DELETE FROM code_context_postings WHERE repository_id=?", (rid,))
                db.execute("DELETE FROM code_context_documents WHERE repository_id=?", (rid,))
                db.execute("DELETE FROM code_files WHERE repository_id=?", (rid,))
                db.execute("DELETE FROM code_upstream_symbols WHERE repository_id=?", (rid,))
                db.execute("DELETE FROM code_upstream_backends WHERE repository_id=?", (rid,))
            return {
                "status": "unregistered",
                "repository": root,
                "repository_revision": revision,
                "scope": scope,
                "shared_index_retained": not removed,
                "index_rows_removed": sum(value for key, value in expected["counts"].items()
                                           if key != "code_memory_links") if removed else 0,
                "code_memory_links_retained": True,
                "durable_memories_touched": False,
            }

    def _untracked_commitment(self, root, revision, branch, principal, eligible):
        return {
            "repository": root,
            "revision": revision,
            "branch": branch,
            "policy": self._untracked_policy_receipt(),
            **self._principal_binding(principal, self.store.namespace, self.store.workspace),
            "eligible_paths": eligible,
        }

    def preview_untracked(self, repository, offset=0, limit=100, preview_token=None, principal=None):
        """Read-only, paged preview; only paths actually returned become reviewable."""
        if type(offset) is not int or not 0 <= offset <= self.MAX_TRACKED_PATHS:
            raise ValueError("offset must be a bounded non-negative integer")
        if type(limit) is not int or not 1 <= limit <= self.MAX_UNTRACKED_PREVIEW_PAGE:
            raise ValueError("limit must be between 1 and 100")
        if preview_token is not None and (
            not isinstance(preview_token, str) or not 40 <= len(preview_token) <= 128
        ):
            raise ValueError("preview_token must be bounded text")
        if not isinstance(repository, str) or not repository or len(repository) > 4096:
            raise ValueError("repository must be a bounded non-empty path")
        root, revision, branch = self._repo(repository)
        self._require_scoped_repository(root)
        now = time.monotonic()
        with self._untracked_preview_lock:
            for token, item in list(self._untracked_previews.items()):
                if item["expires_at"] <= now:
                    del self._untracked_previews[token]
            session = self._untracked_previews.get(preview_token) if preview_token else None
            if preview_token is not None and session is None:
                raise ValueError("untracked preview is unavailable, expired, or already used")
        eligible, excluded = self._untracked_inventory(root)
        commitment = self._untracked_commitment(root, revision, branch, principal, eligible)
        commitment_bytes = json.dumps(commitment, sort_keys=True, separators=(",", ":")).encode()
        commitment_hash = hashlib.sha256(commitment_bytes).hexdigest()
        if session is not None:
            if (session["expires_at"] <= now or session["commitment_hash"] != commitment_hash
                    or session["binding"] != self._principal_binding(
                        principal, self.store.namespace, self.store.workspace
                    )):
                with self._untracked_preview_lock:
                    self._untracked_previews.pop(preview_token, None)
                raise ValueError("untracked preview changed or expired; preview again")
            token = preview_token
        else:
            state_bytes = 1024
            token = secrets.token_urlsafe(32)
            session = {
                "created_at": now,
                "expires_at": now + self.UNTRACKED_PREVIEW_TTL,
                "retained_bytes": state_bytes,
                "commitment_hash": commitment_hash,
                "binding": self._principal_binding(
                    principal, self.store.namespace, self.store.workspace
                ),
                "repository": root,
                "revision": revision,
                "branch": branch,
                "policy": self._untracked_policy_receipt(),
                "viewed_paths": set(),
                "viewed_path_bytes": 0,
            }
            with self._untracked_preview_lock:
                principal_sessions = [
                    key for key, item in self._untracked_previews.items()
                    if item["binding"] == session["binding"]
                ]
                principal_bytes = sum(
                    self._untracked_previews[key]["retained_bytes"]
                    for key in principal_sessions
                )
                global_bytes = sum(
                    item["retained_bytes"] for item in self._untracked_previews.values()
                )
                while principal_sessions and (
                    len(principal_sessions) >= self.MAX_UNTRACKED_PREVIEWS_PER_PRINCIPAL
                    or principal_bytes + state_bytes > self.MAX_UNTRACKED_PREVIEW_STATE_BYTES_PER_PRINCIPAL
                ):
                    oldest = min(principal_sessions, key=lambda key: self._untracked_previews[key]["created_at"])
                    principal_bytes -= self._untracked_previews[oldest]["retained_bytes"]
                    global_bytes -= self._untracked_previews[oldest]["retained_bytes"]
                    del self._untracked_previews[oldest]
                    principal_sessions.remove(oldest)
                while self._untracked_previews and (
                    len(self._untracked_previews) >= self.MAX_UNTRACKED_PREVIEWS
                    or global_bytes + state_bytes > self.MAX_UNTRACKED_PREVIEW_STATE_BYTES_GLOBAL
                ):
                    oldest = min(self._untracked_previews, key=lambda key: self._untracked_previews[key]["created_at"])
                    global_bytes -= self._untracked_previews[oldest]["retained_bytes"]
                    if oldest in principal_sessions:
                        principal_bytes -= self._untracked_previews[oldest]["retained_bytes"]
                        principal_sessions.remove(oldest)
                    del self._untracked_previews[oldest]
                self._untracked_previews[token] = session
        page = eligible[offset:offset + limit]
        with self._untracked_preview_lock:
            if self._untracked_previews.get(token) is not session:
                raise ValueError("untracked preview expired while paging; preview again")
            new_paths = [item["path"] for item in page if item["path"] not in session["viewed_paths"]]
            extra_bytes = sum(len(item.encode("utf-8")) + 64 for item in new_paths)
            if (session["retained_bytes"] + extra_bytes > self.MAX_UNTRACKED_PREVIEW_STATE_BYTES
                    or len(session["viewed_paths"]) + len(new_paths) > self.MAX_UNTRACKED_REVIEWED_PATHS
                    or session["viewed_path_bytes"] + extra_bytes > self.MAX_UNTRACKED_REVIEWED_PATH_BYTES):
                raise ValueError("untracked review path set exceeds its bounded preview limit")
            binding = session["binding"]
            principal_sessions = [
                item for item in self._untracked_previews.values()
                if item["binding"] == binding
            ]
            global_bytes = sum(item["retained_bytes"] for item in self._untracked_previews.values())
            principal_bytes = sum(item["retained_bytes"] for item in principal_sessions)
            if (principal_bytes + extra_bytes > self.MAX_UNTRACKED_PREVIEW_STATE_BYTES_PER_PRINCIPAL
                    or global_bytes + extra_bytes > self.MAX_UNTRACKED_PREVIEW_STATE_BYTES_GLOBAL):
                raise ValueError("untracked preview cache memory limit reached; start a fresh preview later")
            session["viewed_paths"].update(new_paths)
            session["viewed_path_bytes"] += extra_bytes
            session["retained_bytes"] += extra_bytes
        return {
            "version": self.UNTRACKED_PREVIEW_VERSION,
            "repository": root,
            "revision": revision,
            "branch": branch,
            "policy_fingerprint": commitment["policy"]["fingerprint"],
            "offset": offset,
            "limit": limit,
            "eligible_count": len(eligible),
            "eligible_paths": [{"path": item["path"], "size": item["size"]} for item in page],
            "excluded_counts": excluded,
            "preview_token": token,
            "next_offset": offset + len(page) if offset + len(page) < len(eligible) else None,
            "complete": offset + len(page) >= len(eligible),
            "read_only": True,
        }

    def _consume_untracked_preview(self, repository, paths, preview_token, principal, budget):
        if not isinstance(paths, list) or not 1 <= len(paths) <= self.MAX_UNTRACKED_SELECTION_PATHS:
            raise ValueError("untracked_paths must contain between 1 and 100 paths")
        if any(not isinstance(item, str) or not item or len(item) > 4096 for item in paths):
            raise ValueError("untracked_paths must contain bounded path strings")
        if len(set(paths)) != len(paths):
            raise ValueError("untracked_paths must be unique")
        if not isinstance(preview_token, str) or not 40 <= len(preview_token) <= 128:
            raise ValueError("a current untracked preview_token is required")
        root, revision, branch = self._repo(repository, budget)
        self._require_scoped_repository(root)
        binding = self._principal_binding(principal, self.store.namespace, self.store.workspace)
        with self._untracked_preview_lock:
            session = self._untracked_previews.get(preview_token)
            if session is None:
                raise ValueError("untracked preview is unavailable, expired, or already used")
            if session["expires_at"] <= time.monotonic():
                del self._untracked_previews[preview_token]
                raise ValueError("untracked preview expired; preview again")
            if session["binding"] != binding:
                raise ValueError("untracked preview belongs to a different principal or scope")
        eligible, _ = self._untracked_inventory(root, budget)
        commitment = self._untracked_commitment(root, revision, branch, principal, eligible)
        commitment_hash = hashlib.sha256(
            json.dumps(commitment, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if (session["commitment_hash"] != commitment_hash
                or session["repository"] != root
                or session["revision"] != revision
                or session["branch"] != branch
                or session["policy"] != self._untracked_policy_receipt()):
            with self._untracked_preview_lock:
                self._untracked_previews.pop(preview_token, None)
            raise ValueError("untracked preview changed; preview again before refresh")
        if not set(paths) <= session["viewed_paths"]:
            raise ValueError("selected paths must have appeared in a reviewed preview page")
        eligible_by_path = {item["path"]: item for item in eligible}
        if not set(paths) <= eligible_by_path.keys():
            raise ValueError("selected untracked path disappeared or is no longer eligible")
        if sum(eligible_by_path[item]["size"] for item in paths) > self.MAX_UNTRACKED_SELECTION_BYTES:
            raise ValueError("untracked selection exceeds the aggregate byte limit")
        with self._untracked_preview_lock:
            if self._untracked_previews.get(preview_token) is not session:
                raise ValueError("untracked preview was already used")
            del self._untracked_previews[preview_token]
        return root, revision, branch, {item: eligible_by_path[item] for item in paths}, session["policy"]

    def _read_source(self, root, rel, max_bytes=2_000_000):
        """Read bounded regular-file bytes through no-follow directory handles.

        Handles pin the traversed directories against pathname substitution;
        they do not lock file content or create an atomic repository snapshot.
        """
        root_path, relative = Path(root), Path(rel)
        if not root_path.is_absolute() or relative.is_absolute() or ".." in relative.parts:
            return None
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            with ExitStack() as handles:
                directory = os.open(root_path.anchor, flags)
                handles.callback(os.close, directory)
                for part in (*root_path.parts[1:], *relative.parts[:-1]):
                    directory = os.open(part, flags, dir_fd=directory)
                    handles.callback(os.close, directory)
                descriptor = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     dir_fd=directory)
                handles.callback(os.close, descriptor)
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        return None
                    data = stream.read(max_bytes + 1)
        except OSError:
            return None
        return data if len(data) <= max_bytes else None

    def _language(self, rel):
        return {".py":"python", ".js":"javascript", ".jsx":"javascript", ".ts":"typescript", ".tsx":"typescript", ".java":"java", ".go":"go", ".rs":"rust"}.get(Path(rel).suffix.lower())

    def _safe_text(self, data):
        if b"\0" in data[:8192]: return None
        try: text = data.decode("utf-8")
        except UnicodeDecodeError: return None
        # The policy is character-based after UTF-8 decoding, unlike the NUL
        # byte prefix above. Scan in C and stop after the fifth disallowed
        # control; never allocate a match list or inspect beyond 8192 chars.
        for count, _ in enumerate(re.finditer(r"[\x00-\x08\x0e-\x1f]", text[:8192]), 1):
            if count > 4: return None
        return text

    def _extract_python(self, text, path):
        try: tree = ast.parse(text, filename=path)
        except SyntaxError: return [], []
        symbols, edges = [], []
        path_parts = Path(path).parent.parts

        def import_module(module, level=0):
            if not level:
                return module
            if level > len(path_parts):
                return None
            base = path_parts[:len(path_parts) - level + 1]
            tail = module.split('.') if module else []
            return '.'.join((*base, *tail)) or None

        def bind_alias(bindings, name, target):
            if name in bindings and bindings[name] != target:
                bindings[name] = None
            else:
                bindings[name] = target

        def import_bindings(statement):
            bindings = {}
            star_import = False
            if isinstance(statement, ast.Import):
                for item in statement.names:
                    local = item.asname or item.name.split('.')[0]
                    bind_alias(bindings, local, item.name if item.asname else item.name.split('.')[0])
            elif isinstance(statement, ast.ImportFrom):
                module = import_module(statement.module or '', statement.level)
                for item in statement.names:
                    if item.name == '*':
                        star_import = True
                    else:
                        local = item.asname or item.name
                        bind_alias(bindings, local, f'{module}.{item.name}' if module else None)
            return bindings, star_import

        def scope_environment(node, inherited_aliases, inherited_blocked, inherited_star, module_scope=False):
            body = node.body if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else []
            direct_imports = {}
            local_star = False
            for statement in body:
                if isinstance(statement, (ast.Import, ast.ImportFrom)):
                    bindings, star = import_bindings(statement)
                    for name, target in bindings.items():
                        bind_alias(direct_imports, name, target)
                    local_star = local_star or star
            direct_import_ids = {id(statement) for statement in body
                                 if isinstance(statement, (ast.Import, ast.ImportFrom))}
            assignments, definitions, star_any = set(), set(), False

            def collect(current):
                nonlocal star_any
                for child in ast.iter_child_nodes(current):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        if hasattr(child, 'name'):
                            definitions.add(child.name)
                        continue
                    if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                        assignments.add(child.id)
                    if isinstance(child, ast.arg):
                        assignments.add(child.arg)
                    if isinstance(child, ast.ExceptHandler) and child.name:
                        assignments.add(child.name)
                    if isinstance(child, ast.Import):
                        if id(child) not in direct_import_ids:
                            assignments.update(item.asname or item.name.split('.')[0]
                                               for item in child.names)
                        continue
                    if isinstance(child, ast.ImportFrom):
                        star_any = star_any or any(item.name == '*' for item in child.names)
                        if id(child) not in direct_import_ids:
                            assignments.update(item.asname or item.name for item in child.names
                                               if item.name != '*')
                        continue
                    collect(child)

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                assignments.update(arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs))
                if args.vararg:
                    assignments.add(args.vararg.arg)
                if args.kwarg:
                    assignments.add(args.kwarg.arg)
            collect(node)
            local_star = local_star or star_any
            shadowed = set(inherited_blocked)
            shadowed.update(assignments)
            shadowed.update(definitions if not module_scope else definitions & (set(inherited_aliases) | set(direct_imports)))
            aliases = dict(inherited_aliases)
            for name in shadowed:
                aliases.pop(name, None)
            for name, target in direct_imports.items():
                if name not in assignments and name not in shadowed:
                    aliases[name] = target
                    shadowed.discard(name)
            return aliases, shadowed, inherited_star or local_star

        module_aliases, module_blocked, module_star = scope_environment(
            tree, {}, set(), False, module_scope=True)

        def walk(node, scope="", aliases=None, blocked=None, star_import=False, class_scope=False):
            aliases = module_aliases if aliases is None else aliases
            blocked = module_blocked if blocked is None else blocked
            for child in ast.iter_child_nodes(node):
                kind = None
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    kind = "function"
                elif isinstance(child, ast.ClassDef):
                    kind = "class"
                if kind:
                    q = (scope + "." if scope else "") + child.name
                    symbols.append({"name":child.name,"qualified_name":q,"kind":kind,"line":child.lineno,"end_line":getattr(child,"end_lineno",child.lineno),"signature":ast.unparse(child.args) if kind == "function" else None})
                    def relationship_target(expression, relationship):
                        dynamic = isinstance(expression, ast.Call)
                        node = expression.func if dynamic else expression
                        target = self._name(node)
                        if target is None:
                            return "<dynamic>", f"{relationship}_unresolved"
                        first, *rest = target.split(".")
                        if first in blocked or (first in aliases and aliases[first] is None):
                            return target, f"{relationship}_unresolved"
                        if first in aliases:
                            target = ".".join([aliases[first], *rest])
                        return target, f"{relationship}_unresolved" if dynamic else relationship

                    if isinstance(child, ast.ClassDef):
                        for base in child.bases:
                            target, edge_kind = relationship_target(base, "base")
                            edges.append({"target_name": target, "kind": edge_kind,
                                          "line": base.lineno, "source_qualified_name": q})
                        for keyword in child.keywords:
                            if keyword.arg == "metaclass":
                                target = self._name(keyword.value) or "<dynamic>"
                                edges.append({"target_name": target, "kind": "metaclass",
                                              "line": keyword.value.lineno,
                                              "source_qualified_name": q})
                    for decorator in child.decorator_list:
                        target, edge_kind = relationship_target(decorator, "decorator")
                        edges.append({"target_name": target, "kind": edge_kind,
                                      "line": decorator.lineno, "source_qualified_name": q})
                    parent_aliases, parent_blocked, parent_star = aliases, blocked, star_import
                    if class_scope and kind == 'function':
                        parent_aliases, parent_blocked, parent_star = module_aliases, module_blocked, module_star
                    child_aliases, child_blocked, child_star = scope_environment(
                        child, parent_aliases, parent_blocked, parent_star)
                    walk(child, q, child_aliases, child_blocked, child_star, kind == 'class')
                elif isinstance(child, ast.Lambda):
                    child_aliases, child_blocked, child_star = scope_environment(
                        child, aliases, blocked, star_import)
                    walk(child, scope, child_aliases, child_blocked, child_star, class_scope)
                elif isinstance(child, ast.Import):
                    for alias in child.names:
                        edges.append({"target_name":alias.name,"kind":"import","line":child.lineno})
                elif isinstance(child, ast.ImportFrom):
                    module = import_module(child.module or '', child.level)
                    for alias in child.names:
                        target = (f'{module}.{alias.name}' if module and alias.name != '*'
                                  else f'{module}.*' if module else alias.name)
                        edge_kind = 'unresolved' if child.level and module is None else 'import'
                        edges.append({"target_name":target,"kind":edge_kind,"line":child.lineno})
                elif isinstance(child, ast.Call):
                    name = self._name(child.func)
                    if name:
                        first,*rest=name.split('.')
                        edge_kind = 'call'
                        if first in blocked or (first in aliases and aliases[first] is None):
                            edge_kind = 'unresolved'
                        elif first in aliases:
                            name='.'.join([aliases[first],*rest])
                        elif star_import and len(rest) == 0:
                            edge_kind = 'unresolved'
                        edges.append({"target_name":name,"kind":edge_kind,"line":child.lineno})
                    walk(child, scope, aliases, blocked, star_import, class_scope)
                elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                    edge_kind = 'unresolved' if child.id in blocked or star_import else 'reference'
                    target = aliases.get(child.id, child.id)
                    if target is None:
                        target, edge_kind = child.id, 'unresolved'
                    edges.append({"target_name":target,"kind":edge_kind,"line":child.lineno})
                else: walk(child, scope, aliases, blocked, star_import, class_scope)
        symbols.append({"name":Path(path).stem,"qualified_name":Path(path).stem,"kind":"module","line":1,"end_line":max(1,len(text.splitlines())),"signature":None})
        walk(tree, aliases=module_aliases, blocked=module_blocked, star_import=module_star)
        return symbols, edges

    def _extract_python_with_outcome(self, text, path):
        symbols, edges = self._extract_python(text, path)
        # Every successfully parsed source, including an empty module, has a
        # module symbol. The existing extractor returns no rows on syntax error.
        if not symbols:
            return [], [], 'syntax_error'
        outcome = 'declarations' if any(s['kind'] != 'module' for s in symbols) else 'no_declarations'
        return symbols, edges, outcome

    def _name(self, node):
        if isinstance(node, ast.Name): return node.id
        if isinstance(node, ast.Attribute):
            left = self._name(node.value)
            return (left + "." if left else "") + node.attr
        return None

    def _extract_text_language_with_outcome(self, text, path, language, budget=None, worker=None):
        """Extract conservative rows and record whether a grammar parse was possible."""
        try:
            from palimpsest.domains.operations.parsers import extract_tree_with_outcome
            symbols, edges, outcome = extract_tree_with_outcome(
                text,
                path,
                language,
                deadline=budget.deadline if budget is not None else None,
                worker=worker,
            )
            if budget is not None:
                budget.check('parser')
            if outcome == 'parser_unavailable':
                symbols, edges = self._extract_text_language_fallback(text, path, language)
            elif outcome in {'parser_failed', 'parser_resource_limit'}:
                raise OptionalParserRefusal(outcome)
            return symbols, edges, outcome
        except ImportError:
            symbols, edges = self._extract_text_language_fallback(text, path, language)
            return symbols, edges, 'parser_unavailable'

    def _extract_text_language(self, text, path, language):
        """Compatibility API returning structural rows without outcome metadata."""
        symbols, edges, _ = self._extract_text_language_with_outcome(text, path, language)
        return symbols, edges

    def _extract_text_language_fallback(self, text, path, language):
        """Conservative syntax-pattern evidence when an optional parser is absent."""
        symbols, edges = [], []
        lines = text.splitlines()
        def add_symbol(name, kind, line, signature=None):
            if not name or any(s["name"] == name and s["line"] == line for s in symbols): return
            symbols.append({"name": name, "qualified_name": name, "kind": kind,
                            "line": line, "end_line": line, "signature": signature})
        def add_edge(target, kind, line):
            if target and target not in {"if", "for", "while", "switch", "catch", "function", "return"}:
                edges.append({"target_name": target, "kind": kind, "line": line})
        if language in ("javascript", "typescript"):
            for n, line in enumerate(lines, 1):
                m = re.search(r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(([^{}\n]*)\)\s*(?:\{|=>)", line)
                if m: add_symbol(m.group(1), "function", n, m.group(0).strip())
                for m in re.finditer(r"\b(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)\b", line): add_symbol(m.group(1), "class", n, m.group(0).strip())
                for m in re.finditer(r"\b(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)\b", line): add_symbol(m.group(1), "type", n, m.group(0).strip())
                m = re.search(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^\n]*\)|[A-Za-z_$][\w$]*)\s*=>", line)
                if m: add_symbol(m.group(1), "function", n, m.group(0).strip())
                for m in re.finditer(r"\b(?:import|export)\s+(?:[^;\n]*?\s+from\s+)?['\"]([^'\"]+)['\"]|\brequire\(\s*['\"]([^'\"]+)", line):
                    add_edge(m.group(1) or m.group(2), "import", n)
                m = re.search(r"\bimport\s+\{([^}]+)\}\s+from", line)
                if m:
                    for name in re.findall(r"[A-Za-z_$][\w$]*", m.group(1)): add_edge(name, "import", n)
                for m in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\(", line): add_edge(m.group(1), "call", n)
        elif language == "go":
            for n, line in enumerate(lines, 1):
                m = re.search(r"\bfunc\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\([^\n{}]*\).*\{", line)
                if m: add_symbol(m.group(1), "function", n, m.group(0).strip())
                for m in re.finditer(r"\btype\s+([A-Za-z_]\w*)\s+(struct|interface)\b", line): add_symbol(m.group(1), "type", n, m.group(0).strip())
                m = re.search(r"\bimport\s+(?:\([^)]*\)|\"([^\"]+)\")", line)
                if m: add_edge(m.group(1) or "import", "import", n)
                for m in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", line): add_edge(m.group(1), "call", n)
        elif language == "rust":
            for n, line in enumerate(lines, 1):
                for m in re.finditer(r"\b(fn|struct|enum|trait)\s+([A-Za-z_]\w*)", line): add_symbol(m.group(2), "function" if m.group(1) == "fn" else "type", n, m.group(0).strip())
                m = re.search(r"\buse\s+([^;]+)", line)
                if m: add_edge(m.group(1).strip(), "import", n)
                for m in re.finditer(r"\b([A-Za-z_]\w*)\s*!?\s*\(", line): add_edge(m.group(1), "call", n)
        elif language == "java":
            for n, line in enumerate(lines, 1):
                for m in re.finditer(r"\b(class|interface|enum|record)\s+([A-Za-z_]\w*)", line): add_symbol(m.group(2), "class" if m.group(1) == "class" else "type", n, m.group(0).strip())
                m = re.search(r"\b(?:public|private|protected|static|final|abstract|synchronized|native|\s)+[\w<>\[\], ?]+\s+([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", line)
                if m: add_symbol(m.group(1), "function", n, m.group(0).strip())
                m = re.search(r"\bimport\s+([^;]+)", line)
                if m: add_edge(m.group(1).strip(), "import", n)
        return symbols, edges

    def index_repository(self, path, principal=None):
        return self._index_with_budget(
            path, _IngestionBudget(self.INGESTION_TIMEOUT), principal=principal
        )

    def index_selected_untracked(self, path, paths, preview_token, principal, budget):
        root, revision, branch, identities, policy = self._consume_untracked_preview(
            path, paths, preview_token, principal, budget
        )
        return self._index_with_budget(
            root,
            budget,
            untracked_selection=list(paths),
            untracked_identities=identities,
            untracked_revision=(revision, branch),
            untracked_policy=policy, principal=principal,
        )

    def index_untracked(self, repository, untracked_paths, preview_token, principal=None):
        """Explicit, single-use preview-bound index of selected untracked paths."""
        budget = _IngestionBudget(self.INGESTION_TIMEOUT)
        return self.index_selected_untracked(
            repository, untracked_paths, preview_token, principal, budget
        )

    def revision_snapshots(self, path, principal=None, limit=10):
        """List retained metadata-only index revisions for the active scope."""
        from .repository_history import list_snapshots
        with self._conn(write=False) as db:
            return list_snapshots(db, self.store, path, principal, limit)

    def revision_compare(self, path, from_snapshot_id, to_snapshot_id,
                         principal=None, limit=100):
        """Compare two retained metadata-only revisions without reading source."""
        from .repository_history import compare_snapshots
        with self._conn(write=False) as db:
            return compare_snapshots(
                db, self.store, path, principal, from_snapshot_id,
                to_snapshot_id, limit
            )

    def architecture_preview(self, path, snapshot_id, principal=None, limit=20):
        """Return structured static observations without inferring architecture."""
        from .repository_architecture import preview
        return preview(self, path, snapshot_id, principal=principal, limit=limit)

    def architecture_propose(self, path, snapshot_id, observation_ids,
                             manual_statements, principal=None):
        """Store caller-authored architecture notes as consent-gated candidates."""
        from .repository_architecture import propose
        return propose(self, path, snapshot_id, observation_ids,
                       manual_statements, principal=principal)

    def _index_with_budget(self, path, budget, *, untracked_selection=None,
                           untracked_identities=None, untracked_revision=None,
                           untracked_policy=None, principal=None):
        try:
            return self._index_repository(
                path, budget, untracked_selection=untracked_selection,
                untracked_identities=untracked_identities,
                untracked_revision=untracked_revision, untracked_policy=untracked_policy,
                principal=principal,
            )
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if budget.expired() and any(
                reason in message for reason in ('interrupt', 'locked', 'busy')
            ):
                raise RepositoryIngestionDeadlineExceeded(budget.phase) from None
            raise

    def _index_repository(self, path, budget, *, untracked_selection=None,
                          untracked_identities=None, untracked_revision=None,
                          untracked_policy=None, principal=None):
        from palimpsest.parser_worker import ParserWorkerSession

        with ParserWorkerSession(deadline=budget.deadline) as parser_worker:
            return self._index_repository_with_worker(
                path, budget, parser_worker, untracked_selection=untracked_selection,
                untracked_identities=untracked_identities,
                untracked_revision=untracked_revision, untracked_policy=untracked_policy,
                principal=principal,
            )

    def _index_repository_with_worker(self, path, budget, parser_worker, *,
                                       untracked_selection=None, untracked_identities=None,
                                       untracked_revision=None, untracked_policy=None,
                                       principal=None):
        root, revision, branch = self._repo(path, budget)
        if untracked_selection is not None and (revision, branch) != untracked_revision:
            raise ValueError("repository changed after untracked preview; preview again")
        with self._conn(budget=budget) as db:
            current=db.execute('SELECT b.backend,b.version,b.snapshot FROM code_upstream_backends b JOIN code_repositories r ON r.id=b.repository_id WHERE r.path=?',(root,)).fetchone()
        budget.check('sql_or_validation')
        # The CodeGraph (Node) backend was retired in 0.6.0. The selector is
        # refused explicitly; the native AST/tree-sitter index is the only backend.
        from palimpsest.domains.lifecycle.retired import check_environment, refuse
        check_environment(os.environ)
        backend=os.environ.get('PALIMPSEST_CODE_BACKEND')
        if backend not in (None,'','legacy','native'):raise ValueError('unsupported code backend')
        if current and current['backend']=='codegraph':
            # A repository last indexed by the retired upstream engine is not
            # silently re-ranked: it must be re-indexed natively on request.
            if os.environ.get('PALIMPSEST_CODE_REINDEX_RETIRED','').lower() not in {'1','true','yes'}:
                refuse('codegraph', reason='this repository was last indexed by the retired CodeGraph backend; set PALIMPSEST_CODE_REINDEX_RETIRED=1 to rebuild it with the native index (upstream symbol mappings are kept as history)')
        tracked, coverage = self._tracked_inventory(root, budget)
        tracked_paths = set(tracked)
        untracked_paths = list(untracked_selection or ())
        files_to_index = sorted(tracked_paths | set(untracked_paths))
        budget.check('sql_or_validation')
        with self._conn(budget=budget) as db:
            admitted = db.execute('SELECT b.backend,b.version,b.snapshot FROM code_upstream_backends b JOIN code_repositories r ON r.id=b.repository_id WHERE r.path=?',(root,)).fetchone()
            if (admitted and admitted['backend']=='codegraph'
                    and not (current and current['backend']=='codegraph')):
                raise ValueError("index backend changed during indexing")
            current = admitted
            prior = db.execute('SELECT last_indexed FROM code_repositories WHERE path=?',
                               (root,)).fetchone()
            indexed_at = _next_index_timestamp(prior['last_indexed'] if prior else None)
            db.execute("INSERT INTO code_repositories(path,name,revision,branch,last_indexed) VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET name=excluded.name,revision=excluded.revision,branch=excluded.branch,last_indexed=excluded.last_indexed", (root,Path(root).name,revision,branch,indexed_at))
            rid = db.execute("SELECT id FROM code_repositories WHERE path=?",(root,)).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO code_repository_scopes VALUES(?,?,?)",(rid,self.store.namespace,self.store.workspace))
            existing = {}
            for row in db.execute("SELECT * FROM code_files WHERE repository_id=?", (rid,)):
                budget.check('sql_or_validation')
                existing[row["path"]] = dict(row)
            if current and current['backend']=='codegraph':
                # Upstream-imported symbols/edges are replaced by a full native parse:
                # no unchanged file may keep rows the retired engine produced.
                for row in existing.values(): row['hash']=None
                db.execute('DELETE FROM code_upstream_symbols WHERE repository_id=?',(rid,))
            from palimpsest.parser_identity import fingerprint, read_snapshot, read_file_outcomes
            cached_identities, previous_backend = read_snapshot(dict(current) if current else None)
            cached_outcomes = read_file_outcomes(dict(current) if current else None)
            budget.check('sql_or_validation')
            parser_identities = {}
            parser_examples = {}
            parse_outcomes = {}
            seen=set(); indexed=0; skipped=0
            source_identities = {}
            unavailable_counts = {}
            for rel in files_to_index:
                budget.check('source_read')
                data = self._read_source(root, rel)
                budget.check('source_read')
                source_identities[rel] = hashlib.sha256(data).hexdigest() if data is not None else None
                if rel in untracked_paths and data is None:
                    raise ValueError("selected untracked file disappeared before read")
                if data is None:
                    unavailable_counts["unreadable_or_oversize"] = unavailable_counts.get("unreadable_or_oversize", 0) + 1
                    continue
                text=self._safe_text(data)
                if rel in untracked_paths and (
                    text is None or hashlib.sha256(data).hexdigest()
                    != untracked_identities[rel]["content_hash"]
                ):
                    raise ValueError("selected untracked file changed or became unsafe after preview")
                if text is None:
                    unavailable_counts["unsafe_text"] = unavailable_counts.get("unsafe_text", 0) + 1
                    continue
                h=hashlib.sha256(data).hexdigest(); seen.add(rel)
                old=existing.get(rel)
                language = self._language(rel)
                parser_key = str(language) + ":" + Path(rel).suffix
                if parser_key not in parser_identities:
                    budget.check('sql_or_validation')
                    parser_identities[parser_key] = fingerprint(language, rel)
                    budget.check('sql_or_validation')
                    parser_examples[parser_key] = (language, rel)
                parser_fingerprint = parser_identities[parser_key]
                cached_outcome = cached_outcomes.get(rel)
                if (old and old["hash"] == h and cached_outcome
                        and cached_outcome['content_hash'] == h
                        and type(cached_outcome.get('module_imports_unresolved')) is bool
                        and cached_outcome['parser_fingerprint'] == parser_fingerprint
                        and cached_identities.get(parser_key) == parser_fingerprint):
                    parse_outcomes[rel] = dict(cached_outcome)
                    if old['revision'] != revision:
                        db.execute("UPDATE code_memory_links SET status='invalidated',invalidation_reason='revision_changed' WHERE file_id=? AND revision<>?",(old['id'],revision))
                        db.execute("UPDATE code_files SET revision=? WHERE id=?",(revision,old['id']))
                    skipped += 1; continue
                if old:
                    db.execute("UPDATE code_memory_links SET status='invalidated', invalidated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), invalidation_reason=? WHERE repository_id=? AND file_id=? AND (content_hash<>? OR revision<>?)", ('revision_or_hash_changed', rid, old['id'], h, revision))
                    db.execute("DELETE FROM code_symbols WHERE file_id=?", (old["id"],))
                    db.execute("DELETE FROM code_edges WHERE file_id=?", (old["id"],))
                    db.execute("UPDATE code_files SET hash=?,size=?,language=?,revision=?,indexed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",(h,len(data),self._language(rel),revision,old["id"]))
                    fid=old["id"]
                else:
                    cur=db.execute("INSERT INTO code_files(repository_id,path,hash,size,language,revision) VALUES(?,?,?,?,?,?)",(rid,rel,h,len(data),self._language(rel),revision)); fid=cur.lastrowid
                language = self._language(rel)
                budget.check('parser')
                if language == "python":
                    symbols, edges, outcome = self._extract_python_with_outcome(text, rel)
                elif language in {"javascript", "typescript", "go", "rust", "java"}:
                    symbols, edges, outcome = self._extract_text_language_with_outcome(
                        text, rel, language, budget, parser_worker
                    )
                else:
                    symbols, edges, outcome = [], [], 'unsupported_grammar'
                # Synchronous parser calls cannot be preempted; check at their
                # boundary so an over-budget result is never published.
                budget.check('parser')
                parse_outcomes[rel] = {'outcome': outcome, 'content_hash': h,
                                       'parser_fingerprint': parser_fingerprint,
                                       'module_imports_unresolved': False}
                # Keep the file container for admitted lexical fallback
                # declarations too; its presence does not upgrade the typed
                # parser outcome or make module-cycle coverage complete.
                if (language in {"javascript", "typescript", "go", "rust", "java"}
                        and (outcome in {"declarations", "no_declarations"}
                             or (outcome == "parser_unavailable" and symbols))):
                    symbols.insert(0, {"name": Path(rel).stem, "qualified_name": Path(rel).stem, "kind": "module", "line": 1, "end_line": max(1, len(text.splitlines())), "signature": None})
                ids={}
                qualified_ids={}
                for s in symbols:
                    budget.check('sql_or_validation')
                    if s["kind"] in ("function", "class"):
                        edges.append({"target_name":s["name"],"kind":"definition","line":s["line"]})
                    cur=db.execute("INSERT INTO code_symbols(repository_id,file_id,name,qualified_name,kind,line,end_line,signature) VALUES(?,?,?,?,?,?,?,?)",(rid,fid,s["name"],s["qualified_name"],s["kind"],s["line"],s["end_line"],s["signature"])); ids.setdefault(s["name"],cur.lastrowid); qualified_ids[s["qualified_name"]]=cur.lastrowid
                # Symbol IDs are fixed for this file's admitted parse. Derive
                # its fallback source once; explicit qualified sources still win.
                module_source_id = ids.get(Path(rel).stem)
                for e in edges:
                    budget.check('sql_or_validation')
                    source_id = qualified_ids.get(e.get("source_qualified_name"), module_source_id)
                    db.execute("INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line) VALUES(?,?,?,?,?,?)",(rid,source_id,e["target_name"],e["kind"],fid,e["line"]))
                indexed += 1
            # Retire absent files inside this transaction before resolving the live snapshot.
            for rel,row in existing.items():
                budget.check('sql_or_validation')
                if rel not in seen:
                    db.execute("DELETE FROM code_symbols WHERE file_id=?",(row['id'],))
                    db.execute("DELETE FROM code_edges WHERE file_id=?",(row['id'],))
                    db.execute("UPDATE code_memory_links SET status='invalidated',invalidation_reason='file_removed' WHERE file_id=?",(row['id'],))
                    db.execute("DELETE FROM code_files WHERE id=?",(row["id"],))
            # Resolve Python names against definitions/imports after the complete snapshot exists.
            budget.check('sql_or_validation')
            resolution_summary = self._resolve_edges(db, rid, budget=budget)
            typescript_alias_receipt = resolution_summary['typescript_path_aliases']
            unresolved_module_imports = resolution_summary['unresolved_module_imports']
            for rel in unresolved_module_imports:
                if rel in parse_outcomes:
                    parse_outcomes[rel]['module_imports_unresolved'] = True
            from .coding_search import refresh_documents
            budget.check('sql_or_validation')
            refresh_documents(self,db,rid,budget=budget)
            for parser_key, (language, rel) in parser_examples.items():
                budget.check('sql_or_validation')
                if fingerprint(language, rel) != parser_identities[parser_key]:
                    raise ValueError("parser identity changed during indexing")
            tracked_indexed = len(seen & tracked_paths)
            tracked_unavailable = sum(
                1 for rel in tracked_paths if rel not in seen
            )
            coverage['indexed_path_count'] = tracked_indexed
            coverage['unavailable_path_count'] = tracked_unavailable
            coverage['unavailable_path_counts'] = dict(sorted(unavailable_counts.items()))
            coverage['partial'] = bool(coverage['excluded_path_count'] or tracked_unavailable)
            from .module_cycles import summarize_module_cycles
            parser_outcomes_valid = all(
                item['outcome'] in {'declarations', 'no_declarations'}
                for item in parse_outcomes.values()
            ) and len(parse_outcomes) == len(seen)
            has_unresolved_module_imports = any(
                item.get('module_imports_unresolved') is not False
                for item in parse_outcomes.values()
            )
            parser_complete = parser_outcomes_valid and not has_unresolved_module_imports
            module_cycles = summarize_module_cycles(
                resolution_summary['module_edges'],
                complete=not coverage['partial'] and parser_complete,
                reason=("policy_coverage_incomplete" if coverage['partial'] else
                        "unresolved_module_imports" if has_unresolved_module_imports else
                        "parser_outcomes_incomplete" if not parser_complete else None),
            )
            snapshot = {"version": "parser-cache-v1", "fingerprints": parser_identities,
                        "previous_backend": previous_backend,
                        "parse_outcomes": parse_outcomes,
                        "exclusion_policy": coverage,
                        "typescript_path_aliases": typescript_alias_receipt,
                        "module_cycles": module_cycles}
            db.execute("INSERT INTO code_upstream_backends(repository_id,backend,version,snapshot) VALUES(?,?,?,?) ON CONFLICT(repository_id) DO UPDATE SET backend=excluded.backend,version=excluded.version,snapshot=excluded.snapshot",
                       (rid,self.NATIVE_BACKEND,self.NATIVE_BACKEND_VERSION,json.dumps(snapshot,sort_keys=True,separators=(",", ":"))))
            # Refuse a mixed snapshot before the Store unit of work commits.
            # Git metadata alone does not identify the bytes parsed from a dirty
            # worktree. Re-read every tracked path so deletion, replacement, and
            # same-size edits during the transaction roll back all index writes.
            budget.check('sql_or_validation')
            if self._repo(root, budget) != (root, revision, branch):
                raise ValueError("repository revision changed during indexing")
            content_changed = False
            for rel, expected_hash in source_identities.items():
                budget.check('source_read')
                data = self._read_source(root, rel)
                budget.check('source_read')
                actual_hash = hashlib.sha256(data).hexdigest() if data is not None else None
                if actual_hash != expected_hash:
                    content_changed = True
            if self._repo(root, budget) != (root, revision, branch):
                raise ValueError("repository revision changed during indexing")
            if content_changed:
                raise ValueError("repository content changed during indexing; mixed source snapshot refused")
            if (self._exclusion_policy_receipt()['fingerprint']
                    != coverage['fingerprint']):
                raise ExclusionPolicyChangedDuringIndex()
            if untracked_selection is not None and (
                self._untracked_policy_receipt() != untracked_policy
            ):
                raise ValueError("untracked-file policy changed during indexing; preview again")
            from .repository_history_migration import initialize_db as initialize_history
            from .repository_history import capture_snapshot
            budget.check('sql_or_validation')
            initialize_history(db, self.store)
            budget.check('sql_or_validation')
            history_coverage = {
                "status": "complete" if module_cycles["status"] == "complete" else "partial",
                "reason": module_cycles["reason"],
                "policy_fingerprint": coverage["fingerprint"],
                "tracked_path_count": coverage["tracked_path_count"],
                "indexed_path_count": coverage["indexed_path_count"],
                "excluded_path_count": coverage["excluded_path_count"],
                "unavailable_path_count": coverage["unavailable_path_count"],
                "explicitly_selected_untracked_count": len(set(seen) - tracked_paths),
            }
            history_receipt = capture_snapshot(
                self, db, rid, root, revision, branch, principal=principal,
                budget=budget, coverage=history_coverage,
            )
            budget.check('sql_or_validation')
            return {"repository":root,"revision":revision,"branch":branch,"file_count":len(seen),"files_indexed":indexed,"files_skipped":skipped,"untracked_file_count":len(set(seen) - tracked_paths),"backend":self.NATIVE_BACKEND,"backend_version":self.NATIVE_BACKEND_VERSION,"coverage":coverage,**({"revision_history":history_receipt} if history_receipt else {}),**({"migrated_from":"codegraph"} if current and current['backend']=='codegraph' else {})}

    def _resolve_edges(self, db, rid, budget=None):
        symbols = db.execute("SELECT s.id,s.name,s.qualified_name,s.kind,s.file_id,f.path,f.language FROM code_symbols s JOIN code_files f ON f.id=s.file_id WHERE s.repository_id=?", (rid,)).fetchall()
        # File paths belong to this admitted symbol snapshot. Derive Python
        # module/package names once per file, never across resolver requests.
        python_paths = {}
        def python_path(path):
            if path not in python_paths:
                value = Path(path)
                python_paths[path] = (
                    str(value.with_suffix('')).replace('/', '.'),
                    str(value.parent).replace('/', '.'),
                    value.stem,
                )
            return python_paths[path]

        by_name = {}
        for row in symbols:
            if budget is not None:
                budget.check('sql_or_validation')
            by_name.setdefault(row["name"], []).append(row)
            by_name.setdefault(row["qualified_name"], []).append(row)
        from palimpsest.domains.operations.typescript_path_aliases import MAX_CONFIGS, Resolver as TypeScriptPathResolver
        config_files = db.execute('''SELECT path,hash FROM code_files WHERE repository_id=?
            AND (path='tsconfig.json' OR path LIKE '%/tsconfig.json'
                 OR path LIKE 'tsconfig.%.json' OR path LIKE '%/tsconfig.%.json')
            ORDER BY path LIMIT ?''', (rid, MAX_CONFIGS + 1)).fetchall()
        repo_root = self._repo_root(rid, db)
        aliases = TypeScriptPathResolver(
            root=repo_root,
            configs=config_files,
            read_source=lambda path, **kwargs: self._read_source(repo_root, path, **kwargs),
            check=(lambda: budget.check('source_read')) if budget is not None else None,
        )
        module_symbols_by_path = {
            row['path']: row for row in symbols
            if row['kind'] == 'module' and row['language'] in {'typescript', 'javascript'}
        }
        module_paths = set(module_symbols_by_path)
        db.execute("DELETE FROM code_edges WHERE repository_id=? AND kind='configuration'",(rid,))
        edges = db.execute("SELECT e.id,e.source_symbol_id,e.target_name,e.kind,e.file_id,e.resolved_symbol_id,e.resolution,e.precision,f.language,f.path source_path FROM code_edges e JOIN code_files f ON f.id=e.file_id WHERE e.repository_id=?", (rid,)).fetchall()
        edges_by_file = {}
        resolved_by_id = {}
        module_symbols_by_id = {row['id']: row for row in symbols if row['kind'] == 'module'}
        symbol_by_id = {row['id']: row for row in symbols}
        module_edges = []
        unresolved_module_imports = set()
        target_basenames = {}
        target_candidates = {}
        for e in edges:
            if budget is not None:
                budget.check('sql_or_validation')
            edges_by_file.setdefault(e["file_id"], []).append(e)
            target = e["target_name"]
            # Targets belong to this admitted edge snapshot. Parse each exact
            # string once, without sharing derived values across requests.
            if target not in target_basenames:
                target_basenames[target] = Path(target.rstrip("/")).stem if ("/" in target or target.startswith(".")) else target.split(".")[-1]
            basename = target_basenames[target]
            # Only the pre-filter candidate set is target-local. Alias,
            # language, kind and source-path checks below remain per edge.
            if target not in target_candidates:
                candidates = by_name.get(target, []) or by_name.get(basename, [])
                target_candidates[target] = tuple({row["id"]: row for row in candidates}.values())
            candidates = target_candidates[target]
            alias_match = None
            if e['language'] == 'typescript' and e['kind'] == 'import':
                alias_match = aliases.resolve(e['source_path'], target, module_paths)
                if alias_match['status'] in {'no_config', 'no_match'}:
                    alias_match = None
            if e['kind'] == 'unresolved' or e['kind'] in {
                'base_unresolved', 'decorator_unresolved', 'metaclass'
            }:
                candidates = []
            elif alias_match is not None:
                candidates = ([module_symbols_by_path[alias_match['path']]]
                              if alias_match['status'] == 'resolved' else [])
            elif (e['language'] == 'typescript' and e['kind'] == 'import'
                  and '/' in target and not target.startswith('.')):
                # Bare/path-like specifiers are not basename evidence. A
                # missing alias rule must not attach them to an unrelated
                # same-named module elsewhere in the repository.
                candidates = []
            elif e['kind'] == 'import' and e['language'] == 'python':
                if target.endswith('.*'):
                    candidates = []
                elif '.' not in target:
                    candidates = [row for row in candidates if row['kind'] == 'module'
                                  and python_path(row['path'])[0] == target]
                else:
                    candidates = [row for row in candidates if row['kind'] != 'module' and (
                        row['qualified_name'] == target
                        or python_path(row['path'])[0] + '.' + row['qualified_name'] == target
                        or (python_path(row['path'])[1] + '.' + row['qualified_name'] == target
                            and python_path(row['path'])[2] == '__init__'))]
            elif e['kind'] == 'base':
                candidates = [row for row in candidates if row['kind'] in {'class', 'type'}]
            elif e['kind'] == 'decorator':
                candidates = [row for row in candidates if row['kind'] in {'class', 'function'}]
            elif '.' in target and '/' not in target and not target.startswith('.'):
                # Qualified imports must agree with module path, not just a unique basename.
                candidates=[row for row in candidates if row['qualified_name']==target or
                    python_path(row['path'])[0]+'.'+row['qualified_name']==target or
                    (python_path(row['path'])[1]+'.'+row['qualified_name']==target and python_path(row['path'])[2]=='__init__')]
            # A same-name definition is useful evidence but remains ambiguous when multiple files define it.
            resolved = candidates[0] if len(candidates) == 1 else None
            if alias_match is not None and alias_match['status'] != 'resolved':
                resolved = None
            resolution = "resolved" if resolved else "unresolved"
            precision = 1.0 if resolved else 0.0
            kind = e["kind"]
            if (kind in ("call", "reference", "import") and not resolved
                    and not (e['language'] == 'typescript' and kind == 'import')):
                kind = "unresolved"
            binding = (kind, resolved["id"] if resolved else None, resolution, precision)
            # The admitted edge snapshot contains the current binding. Avoid
            # identical SQL writes, but still recompute every resolution and
            # execute the same deadline checks before making this comparison.
            if binding != (e["kind"], e["resolved_symbol_id"], e["resolution"], e["precision"]):
                db.execute("UPDATE code_edges SET kind=?,resolved_symbol_id=?,resolution=?,precision=? WHERE id=?", (*binding, e["id"]))
            resolved_by_id[e['id']] = resolved['id'] if resolved else None
            source_module = module_symbols_by_id.get(e['source_symbol_id'])
            if source_module is not None and e['kind'] == 'import':
                if resolved is None:
                    unresolved_module_imports.add(source_module['path'])
                elif resolved['kind'] == 'module':
                    module_edges.append({
                        'source_path': source_module['path'],
                        'source_name': source_module['qualified_name'],
                        'target_path': resolved['path'],
                        'target_name': resolved['qualified_name'],
                    })
        # Tests and declarative configuration are first-class evidence, not Python semantic claims.
        files = db.execute("SELECT id,path,hash FROM code_files WHERE repository_id=?", (rid,)).fetchall()
        for f in files:
            if budget is not None:
                budget.check('sql_or_validation')
            path = f["path"]
            if not (path.startswith("tests/") or path.startswith("test_") or "/tests/" in path):
                continue
            # The admitted repository edge snapshot is already in memory.
            # Do not rescan its unindexed file_id column for each test file.
            for e in edges_by_file.get(f["id"], ()):
                resolved_id = resolved_by_id.get(e['id'])
                if resolved_id is not None and e['kind'] in ('call', 'reference', 'import'):
                    db.execute("UPDATE code_edges SET kind='test',resolution='resolved',precision=1.0,resolved_symbol_id=? WHERE id=?", (resolved_id,e["id"]))

        # Configuration targets depend only on this admitted symbol snapshot,
        # not on the source file. Never retain these bindings across requests.
        configuration_targets = {}
        # A literal's dotted prefix is immutable within this admitted symbol
        # snapshot. File containment remains independently computed below.
        configuration_literal_prefixes = {}
        for f in files:
            if budget is not None:
                budget.check('source_read')
            if Path(f["path"]).suffix.lower() not in (".toml", ".yaml", ".yml", ".ini", ".cfg", ".json"):
                continue
            data = self._read_source(repo_root, f["path"])
            if budget is not None:
                budget.check('source_read')
            # Bind derived edges to the captured source, not a transient reread
            # that can disappear before the final repository snapshot check.
            if data is None or hashlib.sha256(data).hexdigest() != f["hash"]:
                continue
            text = self._safe_text(data)
            if text is None: continue
            # Every admitted literal is dotted: either q itself or "." + name.
            # Dot-free text cannot match, so avoid the entire symbol scan.
            if "." not in text: continue
            # Cache literal containment only within this already-read file.
            # Repeated names/qualified aliases otherwise rescan large reports
            # thousands of times. Preserve the existing substring semantics.
            # Every dotted literal must contain its first four-character
            # dotted fragment. Scan this file once instead of searching it for
            # every absent name. Overlapping dots and all Unicode/newlines are
            # retained. The set is bounded; saturation uses the original path.
            dotted_prefixes = set()
            for match in re.finditer(r"(?=(\..{3}))", text, re.DOTALL):
                if budget is not None:
                    budget.check('sql_or_validation')
                dotted_prefixes.add(match.group(1))
                if len(dotted_prefixes) > 4096:
                    dotted_prefixes = None
                    break
            literal_matches = {}
            def contains(literal):
                if literal not in literal_matches:
                    if literal not in configuration_literal_prefixes:
                        dot = literal.find(".")
                        configuration_literal_prefixes[literal] = (
                            literal[dot:dot + 4]
                            if dot >= 0 and len(literal) - dot >= 4 else None
                        )
                    prefix = configuration_literal_prefixes[literal]
                    if (dotted_prefixes is not None and prefix is not None
                            and prefix not in dotted_prefixes):
                        literal_matches[literal] = False
                    else:
                        literal_matches[literal] = literal in text
                return literal_matches[literal]
            for q, candidates in by_name.items():
                if budget is not None:
                    budget.check('sql_or_validation')
                # Repeated aliases for ONE symbol are harmless, but a literal
                # cannot choose among distinct definitions of the same key.
                if q not in configuration_targets:
                    first = candidates[0]
                    configuration_targets[q] = (
                        None if any(row["id"] != first["id"] for row in candidates)
                        else (first["name"], first["id"])
                    )
                target = configuration_targets[q]
                if target is None:
                    continue
                name, symbol_id = target
                # Same-ID aliases have the same name. A dot-prefixed name
                # already contains the bare key, so do not probe it twice.
                if "." not in q:
                    if not contains("." + name): continue
                elif not contains(q) and not contains("." + name): continue
                if budget is not None:
                    budget.check('sql_or_validation')
                db.execute("INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision) VALUES(?,?,?,?,?,?,?,?,?)", (rid,None,name,"configuration",f["id"],1,symbol_id,"resolved",1.0))
        return {
            'typescript_path_aliases': aliases.receipt,
            'module_edges': module_edges,
            'unresolved_module_imports': unresolved_module_imports,
        }

    def _repo_root(self, rid, db):
        return db.execute("SELECT path FROM code_repositories WHERE id=?", (rid,)).fetchone()[0]

    def _rid(self, path=None, require_current_policy=True):
        with self._conn(write=False) as db:
            if path: root=os.path.realpath(self._repo(path)[0])
            else:
                row=db.execute(f'''SELECT r.id,{self._snapshot_policy_sql()} FROM code_repositories r
                    JOIN code_repository_scopes s ON s.repository_id=r.id
                    LEFT JOIN code_upstream_backends b ON b.repository_id=r.id
                    WHERE s.namespace=? AND s.workspace=?
                    ORDER BY r.last_indexed DESC LIMIT 1''',
                    (self.store.namespace,self.store.workspace)).fetchone()
                if row and require_current_policy:
                    policy = self._exclusion_policy_status_from_sql(
                        row['manifest_version'], row['exclusion_policy'], row['snapshot_json_valid']
                    )
                    if policy['refresh_required']:
                        raise ExclusionPolicyRefreshRequired()
                return row['id'] if row else None
            row=db.execute(f'''SELECT r.id,{self._snapshot_policy_sql()} FROM code_repositories r
                JOIN code_repository_scopes s ON s.repository_id=r.id
                LEFT JOIN code_upstream_backends b ON b.repository_id=r.id
                WHERE r.path=? AND s.namespace=? AND s.workspace=?''',
                (root,self.store.namespace,self.store.workspace)).fetchone()
            if row and require_current_policy:
                policy = self._exclusion_policy_status_from_sql(
                    row['manifest_version'], row['exclusion_policy'], row['snapshot_json_valid']
                )
                if policy['refresh_required']:
                    raise ExclusionPolicyRefreshRequired()
            return row['id'] if row else None

    def status(self, path=None):
        with self._conn(write=False) as db:
            rid=self._rid(path, require_current_policy=False)
            if rid is None: return {"file_count":0,"symbol_count":0,"edge_count":0}
            repo=db.execute("SELECT * FROM code_repositories WHERE id=?",(rid,)).fetchone()
            upstream=db.execute('''SELECT backend,version,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN
                         CASE WHEN json_valid(snapshot)
                              THEN json_extract(snapshot,'$.version') END END AS manifest_version,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN
                         CASE WHEN json_valid(snapshot)
                              THEN json_extract(snapshot,'$.exclusion_policy') END END AS exclusion_policy,
                    CASE WHEN snapshot IS NULL THEN 1
                         WHEN length(CAST(snapshot AS BLOB))>? THEN 1
                         WHEN json_valid(snapshot)=0 THEN 0 ELSE 1 END AS snapshot_json_valid,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN
                         CASE WHEN json_valid(snapshot)
                              THEN json_extract(snapshot,'$.typescript_path_aliases') END END AS typescript_path_aliases,
                    length(CAST(snapshot AS BLOB)) AS snapshot_bytes
                FROM code_upstream_backends WHERE repository_id=?''',
                (self.MAX_INDEX_METADATA_BYTES, self.MAX_INDEX_METADATA_BYTES,
                 self.MAX_INDEX_METADATA_BYTES, self.MAX_TYPESCRIPT_ALIAS_RECEIPT_BYTES,
                 rid)).fetchone()
            backend=upstream['backend'] if upstream else self.NATIVE_BACKEND
            policy_status=self._exclusion_policy_status_from_sql(
                upstream['manifest_version'] if upstream else None,
                upstream['exclusion_policy'] if upstream else None,
                upstream['snapshot_json_valid'] if upstream else True,
            )
            alias_status = None
            if upstream is not None:
                if upstream['snapshot_bytes'] > self.MAX_TYPESCRIPT_ALIAS_RECEIPT_BYTES:
                    alias_status = {"status": "unavailable", "reason": "snapshot_size_limited"}
                elif isinstance(upstream['typescript_path_aliases'], str):
                    try:
                        alias_status = json.loads(upstream['typescript_path_aliases'])
                    except (ValueError, TypeError, RecursionError):
                        alias_status = {"status": "unavailable", "reason": "receipt_invalid"}
                    from palimpsest.domains.operations.typescript_path_aliases import valid_receipt
                    if not valid_receipt(alias_status):
                        alias_status = {"status": "unavailable", "reason": "receipt_invalid"}
                else:
                    alias_status = {"status": "not_recorded"}
            out = {"backend":backend,"backend_version":upstream['version'] if upstream else self.NATIVE_BACKEND_VERSION,"backend_retired":backend=='codegraph',"repository":dict(repo),"file_count":db.execute("SELECT count(*) FROM code_files WHERE repository_id=?",(rid,)).fetchone()[0],"symbol_count":db.execute("SELECT count(*) FROM code_symbols WHERE repository_id=?",(rid,)).fetchone()[0],"edge_count":db.execute("SELECT count(*) FROM code_edges WHERE repository_id=?",(rid,)).fetchone()[0],"exclusion_policy":policy_status}
            if alias_status is not None:
                out['typescript_path_aliases'] = alias_status
            return out

    def search(self, query, limit=20):
        rid=self._rid(); terms=[x.lower() for x in re.findall(r"\w+",query)]
        with self._conn(write=False) as db:
            rows=db.execute("SELECT f.path,f.language,s.name,s.kind,s.line, s.qualified_name FROM code_files f LEFT JOIN code_symbols s ON s.file_id=f.id WHERE f.repository_id=? ORDER BY f.path,s.line",(rid,)).fetchall() if rid else []
            out=[]
            for r in rows:
                with open(os.path.join(db.execute("SELECT path FROM code_repositories WHERE id=?",(rid,)).fetchone()[0],r["path"]),errors="ignore") as fh: text=fh.read().lower() if rid else ""
                if all(t in text for t in terms): out.append(dict(r))
                if len(out)>=limit: break
            return out

    def symbol_search(self, repository, language=None, kind=None, qualified_name_prefix=None,
                      limit=20, cursor=None):
        """Search one authorized indexed repository using snapshot-bound keyset pages."""
        if not isinstance(repository, str) or not repository or len(repository) > 4096:
            raise ValueError('repository must be a bounded non-empty path')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('limit must be an integer between 1 and 100')
        for name, value, maximum in (('language', language, 64), ('kind', kind, 64),
                                     ('qualified_name_prefix', qualified_name_prefix, 256)):
            if value is not None and (not isinstance(value, str) or not value or len(value) > maximum):
                raise ValueError(f'{name} must be bounded non-empty text when provided')
        root = str(Path(repository).expanduser().resolve())
        filters = {'language': language, 'kind': kind,
                   'qualified_name_prefix': qualified_name_prefix}
        decoded = _decode_symbol_cursor(cursor) if cursor is not None else None
        with self._conn(write=False) as db:
            repo = db.execute('''SELECT r.* FROM code_repositories r
                JOIN code_repository_scopes s ON s.repository_id=r.id
                WHERE r.path=? AND s.namespace=? AND s.workspace=?''',
                (root, self.store.namespace, self.store.workspace)).fetchone()
            if repo is None:
                raise ValueError('repository must be explicitly indexed in this service scope')
            rid = repo['id']
            backend = db.execute('SELECT version,snapshot FROM code_upstream_backends WHERE repository_id=?',
                                 (rid,)).fetchone()
            self._require_current_exclusion_policy(backend['snapshot'] if backend else None)
            snapshot_data = {'repository_id': rid, 'path': root, 'revision': repo['revision'],
                             'last_indexed': repo['last_indexed'],
                             'parser_version': backend['version'] if backend else self.NATIVE_BACKEND_VERSION,
                             'parser_snapshot': backend['snapshot'] if backend else None}
            snapshot = hashlib.sha256(json.dumps(snapshot_data, sort_keys=True,
                                                  separators=(',', ':')).encode()).hexdigest()
            binding = {'version': 'code-symbol-cursor-v1', 'repository': root,
                       'snapshot': snapshot, 'filters': filters, 'limit': limit}
            if decoded is not None:
                if (set(decoded) != set(binding) | {'last'}
                        or any(decoded.get(key) != value for key, value in binding.items())):
                    raise SymbolCursorConflict('symbol index or search filters changed; restart search without a cursor')
                last = decoded.get('last')
                if (not isinstance(last, list) or len(last) != 4 or not isinstance(last[0], str)
                        or type(last[1]) is not int or not isinstance(last[2], str) or type(last[3]) is not int
                        or not 1 <= last[1] <= 2**63 - 1 or not 1 <= last[3] <= 2**63 - 1
                        or '\x00' in last[0] or '\x00' in last[2]):
                    raise SymbolCursorConflict('symbol cursor is invalid; restart search without a cursor')
            else:
                last = None
            clauses = ['s.repository_id=?']
            params = [rid]
            if language is not None:
                clauses.append('f.language=?')
                params.append(language)
            if kind is not None:
                clauses.append('s.kind=?')
                params.append(kind)
            if qualified_name_prefix is not None:
                clauses.append('substr(s.qualified_name,1,?)=?')
                params.extend((len(qualified_name_prefix), qualified_name_prefix))
            if last is not None:
                clauses.append('(f.path,s.line,s.qualified_name,s.id)>(?,?,?,?)')
                params.extend(last)
            rows = db.execute('''SELECT s.id symbol_id,s.name,s.qualified_name,s.kind,s.line,
                    f.path file_path,f.language,f.hash content_hash,f.revision indexed_revision
                FROM code_symbols s JOIN code_files f ON f.id=s.file_id
                WHERE ''' + ' AND '.join(clauses) + '''
                ORDER BY f.path COLLATE BINARY,s.line,s.qualified_name COLLATE BINARY,s.id LIMIT ?''',
                [*params, limit + 1]).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        results = []
        for row in page:
            item = dict(row)
            item['repository'] = root
            results.append(item)
        next_cursor = None
        if has_more and page:
            tail = page[-1]
            next_cursor = _encode_symbol_cursor({**binding, 'last': [tail['file_path'], tail['line'],
                                                                     tail['qualified_name'], tail['symbol_id']]})
        return {'version': 'code-symbol-search-v1', 'repository': root,
                'indexed_revision': repo['revision'], 'snapshot': snapshot,
                'filters': filters, 'limit': limit, 'results': results,
                'has_more': has_more, 'partial': has_more, 'next_cursor': next_cursor,
                'exhaustive_for_filters': not has_more,
                'limitations': ['Results describe the indexed symbol snapshot, not current unindexed worktree bytes.',
                               'A continuation is refused when the repository index snapshot or bound filters change.']}

    def symbol(self, name, limit=50):
        rid=self._rid()
        with self._conn(write=False) as db: return [dict(r) for r in db.execute("SELECT s.*,f.path FROM code_symbols s JOIN code_files f ON f.id=s.file_id WHERE s.repository_id=? AND (s.name=? OR s.qualified_name=?) ORDER BY f.path,s.line LIMIT ?",(rid,name,name,limit))] if rid else []

    def references(self, name, limit=100):
        rid=self._rid()
        with self._conn(write=False) as db:
            rows=[dict(r) for r in db.execute("SELECT e.*,f.path FROM code_edges e JOIN code_files f ON f.id=e.file_id WHERE e.repository_id=? AND (e.target_name IN (?,?) OR e.target_name LIKE ?) ORDER BY f.path,e.line LIMIT ?",(rid,name,name.split(".")[-1],"%."+name.split(".")[-1],limit))] if rid else []
        for row in rows:
            row["resolved"] = row.get("resolution") == "resolved"
        return rows

    def graph_walk(self, name, depth=2, limit=100):
        depth=max(0,min(int(depth),8)); found=[]; frontier={name}; rid=self._rid()
        with self._conn(write=False) as db:
            for d in range(depth+1):
                if not frontier: break
                marks=",".join("?"*len(frontier)); rows=db.execute(f"SELECT target_name,kind,line,file_id FROM code_edges WHERE repository_id=? AND target_name IN ({marks})",[rid,*frontier]).fetchall()
                found.extend({"depth":d,**dict(r)} for r in rows); frontier={r["target_name"] for r in rows} - frontier
                if len(found)>=limit: break
        return found[:limit]

    def impact(self, name, limit=100):
        rows = self.references(name,limit)
        resolved = [r for r in rows if r.get("resolution") == "resolved"]
        return {"results": rows, "precision": (len(resolved) / len(rows) if rows else 0.0), "unresolved": sum(1 for r in rows if r.get("resolution") != "resolved"), "limitations": ["Semantic resolution is bounded to indexed Python definitions and imports"]}

    def link_memory(self, memory_id, repository, path, line, revision, relation="supports", principal=None):
        repo = self._indexed_repo()
        if not repo or os.path.realpath(repository) != repo["path"]:
            raise ValueError("repository is not the indexed repository")
        with self.store.transaction() as db:
            memory = self.store._get(db, memory_id, principal=principal)
            if memory['status'] in {'deleted', 'tombstoned'}:
                raise ValueError('memory not available')
            row=db.execute("SELECT id,hash,revision FROM code_files WHERE repository_id=? AND path=?",(repo["id"],path)).fetchone()
            if not row: raise ValueError("path is not indexed")
            actual=Path(os.path.join(repo["path"],path)).read_bytes(); status="grounded" if hashlib.sha256(actual).hexdigest()==row["hash"] and revision==row["revision"] else "stale"
            agent=getattr(principal,"agent","anonymous"); deployment=getattr(principal,"deployment","anonymous")
            db.execute("INSERT OR REPLACE INTO code_memory_links(namespace,workspace,memory_id,repository_id,file_id,path,line,revision,content_hash,relation,agent,deployment,status,invalidated_at,invalidation_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(self.store.namespace,self.store.workspace,memory_id,repo["id"],row["id"],path,int(line),revision,hashlib.sha256(actual).hexdigest(),relation,agent,deployment,status,None,None))
            return {"memory_id":memory_id,"repository_path":repo["path"],"file_path":path,"line":int(line),"revision":revision,"relation":relation,"status":status,"grounded":status=="grounded","scope":{"namespace":self.store.namespace,"workspace":self.store.workspace}}

    def code_memory_links(self,memory_id=None,limit=100):
        with self._conn(write=False) as db:
            q='SELECT * FROM code_memory_links WHERE namespace=? AND workspace=?'; args=[self.store.namespace,self.store.workspace]
            if memory_id: q+=' AND memory_id=?'; args.append(memory_id)
            q+=' ORDER BY id DESC LIMIT ?'; args.append(max(1,min(int(limit),1000)))
            return [dict(r) for r in db.execute(q,args).fetchall()]

    def _indexed_repo(self, require_current_policy=True):
        with self._conn(write=False) as db:
            row = db.execute(f'''SELECT r.*,{self._snapshot_policy_sql()} FROM code_repositories r
                JOIN code_repository_scopes s ON s.repository_id=r.id
                LEFT JOIN code_upstream_backends b ON b.repository_id=r.id
                WHERE s.namespace=? AND s.workspace=?
                ORDER BY r.last_indexed DESC LIMIT 1''',
                (self.store.namespace,self.store.workspace)).fetchone()
            if row and require_current_policy:
                policy = self._exclusion_policy_status_from_sql(
                    row['manifest_version'], row['exclusion_policy'], row['snapshot_json_valid']
                )
                if policy['refresh_required']:
                    raise ExclusionPolicyRefreshRequired()
            result = dict(row) if row else None
            if result:
                for key in ('manifest_version', 'exclusion_policy', 'snapshot_json_valid'):
                    result.pop(key, None)
            return result

    def evidence(self, name=None, query=None, limit=20, context_lines=3):
        """Return bounded, hash-checked source evidence for an indexed name/query."""
        limit = max(1, min(int(limit), 100)); context_lines = max(0, min(int(context_lines), 20))
        repo = self._indexed_repo()
        if not repo:
            return {"results": [], "indexed_revision": None, "grounded": False}
        terms = [x.lower() for x in re.findall(r"\w+", query or "")]
        with self._conn(write=False) as db:
            if name:
                rows = db.execute("""SELECT f.path,f.hash,f.revision,s.name,s.qualified_name,s.kind,s.line,s.end_line,s.signature,
                    NULL AS edge_kind,NULL AS edge_target,NULL AS edge_line
                    FROM code_symbols s JOIN code_files f ON f.id=s.file_id
                    WHERE s.repository_id=? AND (s.name=? OR s.qualified_name=?)
                    UNION ALL
                    SELECT f.path,f.hash,f.revision,NULL,NULL,NULL,e.line,e.line,NULL,e.kind,e.target_name,e.line
                    FROM code_edges e JOIN code_files f ON f.id=e.file_id
                    WHERE e.repository_id=? AND e.target_name IN (?,?)
                    ORDER BY path,line LIMIT ?""", (repo["id"], name, name, repo["id"], name, name.split(".")[-1], limit)).fetchall()
            else:
                rows = db.execute("SELECT f.path,f.hash,f.revision,s.name,s.qualified_name,s.kind,s.line,s.end_line,s.signature,NULL AS edge_kind,NULL AS edge_target,NULL AS edge_line FROM code_files f LEFT JOIN code_symbols s ON s.file_id=f.id WHERE f.repository_id=? ORDER BY f.path,s.line", (repo["id"],)).fetchall()
            results = []
            for row in rows:
                full = os.path.join(repo["path"], row["path"])
                try:
                    with open(full, "rb") as fh: data = fh.read()
                except OSError:
                    data = None
                stale = data is None or hashlib.sha256(data).hexdigest() != row["hash"]
                text = self._safe_text(data) if data is not None else None
                if not name and not stale and text is not None and not all(t in text.lower() for t in terms):
                    continue
                start = max(1, (row["line"] or 1) - context_lines)
                end = min(len(text.splitlines()) if text is not None else (row["end_line"] or 1), (row["end_line"] or row["line"] or 1) + context_lines)
                snippet = "\n".join(text.splitlines()[start - 1:end]) if text is not None and not stale else None
                results.append({"repository_path": repo["path"], "file_path": row["path"], "line_start": start,
                    "line_end": end, "snippet": snippet, "symbol": {"name": row["name"], "qualified_name": row["qualified_name"], "kind": row["kind"], "signature": row["signature"]},
                    "edge": {"kind": row["edge_kind"], "target_name": row["edge_target"], "line": row["edge_line"]} if row["edge_kind"] else None,
                    "indexed_revision": row["revision"], "grounded": not stale, "status": "stale" if stale else "grounded"})
                if len(results) >= limit: break
            return {"results": results, "indexed_revision": repo["revision"], "grounded": bool(results) and all(r["grounded"] for r in results)}

    def review_context(self, base_revision=None, limit=20):
        """Summarize a bounded Git change set using only the current index graph."""
        limit = max(1, min(int(limit), 100)); repo = self._indexed_repo()
        if not repo:
            return {"error": {"code": "not_indexed", "message": "No indexed repository is available"}}
        root = repo["path"]
        if base_revision is None:
            try: base_revision = self._git(root, "rev-parse", "HEAD^")
            except subprocess.CalledProcessError: return {"error": {"code": "no_parent_revision", "message": "HEAD has no parent revision"}}
        try:
            base = self._git(root, "rev-parse", "--verify", base_revision + "^{commit}")
        except (subprocess.CalledProcessError, OSError):
            return {"error": {"code": "invalid_base_revision", "message": "Base revision could not be resolved", "base_revision": base_revision}}
        try: head = self._git(root, "rev-parse", "HEAD")
        except subprocess.CalledProcessError: head = repo["revision"]
        try:
            changed = self._git(root, "diff", "--name-only", "--diff-filter=ACMRT", base, head).splitlines()
            tracked = set(self._tracked(root)); changed = [p for p in changed if p in tracked]
        except (subprocess.CalledProcessError, OSError):
            return {"error": {"code": "diff_failed", "message": "Git diff could not be computed"}}
        with self._conn(write=False) as db:
            rows = db.execute("SELECT s.name,s.qualified_name,s.kind,f.path,s.line FROM code_symbols s JOIN code_files f ON f.id=s.file_id WHERE s.repository_id=? AND f.path IN ({}) ORDER BY f.path,s.line LIMIT ?".format(",".join("?" * len(changed)) if changed else "NULL"), [repo["id"], *changed, limit]).fetchall() if changed else []
            symbols = [dict(r) for r in rows]
        impacted = []
        seen = set()
        for symbol in symbols:
            for dep in self.impact(symbol["name"], limit=limit).get("results", []):
                item = {"changed_symbol": symbol["name"], "dependent": dep}
                key = repr(item)
                if key not in seen: seen.add(key); impacted.append(item)
                if len(impacted) >= limit: break
            if len(impacted) >= limit: break
        tests = [p for p in self._tracked(root) if re.search(r"(^|/)(test[^/]*)|(?:^|/)tests?/", p, re.I) and (not changed or any(Path(p).stem.replace("test_", "") in Path(c).stem for c in changed))][:limit]
        return {"repository_path": root, "base_revision": base, "head_revision": head, "changed_files": changed[:limit],
            "impacted_symbols": symbols[:limit], "dependents": impacted[:limit], "likely_test_files": tests,
            "precision": (sum(1 for x in impacted if x["dependent"].get("resolution") == "resolved") / len(impacted) if impacted else 0.0), "unresolved": sum(1 for x in impacted if x["dependent"].get("resolution") != "resolved"), "limitations": ["Impact is limited to indexed Python symbols and recorded edges", "Uncommitted changes are not included; re-index before reviewing the current worktree"]}
