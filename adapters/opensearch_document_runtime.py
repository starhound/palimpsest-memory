"""Operator-owned local Git sources on native OpenSearch; no SQLite fallback.

App: in the native credential branch of ``create_authority_app``, register on
its server with ``register_opensearch_document_tools(server,
resolve_source=runtime.resolve_source, read_documents=runtime.read_documents,
read_document=runtime.read_document, current_principal=current_principal)``.
Use the app's existing request-scoped native ``current_principal`` (not the
static read/write role label). Register before constructing the HTTP app.

CLI: load the operator config before any initialization writes. Construct
``OpenSearchDocumentRuntime(store.backend, store.namespace, store.workspace,
config, reserved_indexes=...)`` using the same native authority client; pass
all configured candidate, evidence and credential registry index names as
``reserved_indexes``. The authority and its BSC index are reserved automatically.
Require OpenSearch authority and native credentials when config is present.
After constructing all enabled services (and checking index name collisions),
call ``runtime.initialize()`` in the explicit initialization branch before other
initialization writes. In the serving branch, call ``runtime.verify()`` and
pass ``document_runtime=runtime`` to the app factory; the app's optional keyword
should default to ``None`` and reject a runtime without native credentials.
A CLI hosting its own MCP server must register separately with its own native
principal resolver. Keep ``sync_source(principal, source_id)`` operator-side;
it is not a document MCP tool. Authenticate it through the native registry too.

Config is a mapping with ``repositories`` (alias -> absolute local Git path),
``sources`` (list of objects with ``source_id``, ``alias``, ``ref``, ``index``,
``principal`` and optional ``indexed_commit``), and optional ``list_limit`` and
``sync_state_dir``. For the shipped HTTP CLI, ``expose_sync_history: true`` in
this JSON enables ``source_sync_history`` and requires ``sync_state_dir`` and
an existing maintainer lock for each history read. A principal grant is exactly
``principal_id``, ``agent``, ``deployment`` and ``workspace``. Credentials are
not configuration fields.
Sync requires a private persistent state directory shared by its maintainer
processes. Retry an interrupted sync with the original configuration; it replays
its recorded target. Advance ``indexed_commit`` to the confirmed receipt's target
before syncing a newer head. Writes are CAS-checked, not a multi-document transaction.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock

from palimpsest.knowledge_git import OID_RE, ApprovedGitRepositories, GitLimits
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_document_read import OpenSearchDocumentReader, _hash
from palimpsest.opensearch_search_envelope import complete_search_execution
from palimpsest.opensearch_document_sync import OpenSearchDocumentSync
from palimpsest.security import ROLES, Principal

from .opensearch_document_checkpoint import GitSyncCheckpoint, maintain_git_sync
from .opensearch_local_git_sync import LocalGitOpenSearchAdapter

_INDEX = re.compile(r"[a-z0-9][a-z0-9._-]{0,254}\Z")
_DOCUMENT = re.compile(r"[0-9a-f]{64}\Z")
_IDENTITY = ("agent", "deployment", "workspace")
_GRANT = ("principal_id", *_IDENTITY)
_MAX_SOURCES = 100
_MAX_ITEMS = 1000


def _text(value, label, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(c) < 32 or 127 <= ord(c) < 160 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ValueError(f"invalid {label}")
    return value


def _fields(value, required, optional=()):
    if not isinstance(value, Mapping) or not set(required) <= set(value) <= set(required) | set(optional):
        raise ValueError("invalid document runtime config fields")


class _DocumentAuthority(OpenSearchDocumentSync):
    """Split read-only verification and batch planning from writes."""

    def __init__(self, backend, namespace, workspace, source_id, binding_hash):
        super().__init__(backend, namespace, workspace, source_id)
        self._binding_hash = binding_hash

    def _mapping(self):
        mapping = super()._mapping()
        mapping["_meta"]["operator_binding"] = self._binding_hash
        return mapping

    def verify(self, *, allow_missing=False, require_durable_writes=False):
        root = self.backend._request("GET", "/", root=True)
        cluster = root.get("cluster_uuid") if isinstance(root, dict) else None
        version = root.get("version") if isinstance(root, dict) else None
        if (not isinstance(cluster, str) or not cluster or cluster == "_na_"
                or not isinstance(version, dict) or version.get("distribution") != "opensearch"):
            raise ValueError("unverified OpenSearch document authority")
        current = self.backend._request("GET", "", allow_not_found=True)
        if isinstance(current, dict) and current.get("status") == 404:
            error = current.get("error")
            if (allow_missing and self._identity is None and isinstance(error, dict)
                    and error.get("type") == "index_not_found_exception"
                    and error.get("index") == self.backend.index):
                return cluster, False
            raise ValueError("document index missing; explicit initialization required")
        if not isinstance(current, dict) or set(current) != {self.backend.index}:
            raise ValueError("document authority requires its exact concrete index")
        index = current[self.backend.index]
        settings = index.get("settings") if isinstance(index, dict) else None
        index_settings = settings.get("index") if isinstance(settings, dict) else None
        uuid = index_settings.get("uuid") if isinstance(index_settings, dict) else None
        if (not isinstance(index, dict) or not isinstance(index_settings, dict)
                or index.get("mappings") != self._mapping()
                or index.get("aliases") != {} or not isinstance(uuid, str) or not uuid):
            raise ValueError("document authority schema, scope or index identity mismatch")
        identity = cluster, uuid
        if self._identity is not None and identity != self._identity:
            raise RuntimeError("OpenSearch document authority identity changed")
        if require_durable_writes:
            # OpenSearch defaults to request durability. With async, even an
            # acknowledged write and successful readback can precede translog fsync.
            translog = index_settings.get("translog", {})
            if not isinstance(translog, dict) or translog.get("durability", "request") != "request":
                raise ValueError("document sync requires request translog durability")
        self._identity = identity
        return cluster, True

    @staticmethod
    def _require_complete_shards(response, operation):
        shards = response.get("_shards") if isinstance(response, dict) else None
        if not isinstance(shards, dict):
            raise RuntimeError(f"incomplete document index {operation}")
        total, successful, failed = (shards.get(key) for key in ("total", "successful", "failed"))
        # Broadcast refresh can omit skipped; search must report it explicitly.
        skipped = shards.get("skipped", 0 if operation == "refresh" else None)
        if (type(total) is not int or total <= 0
                or type(successful) is not int or successful != total
                or type(failed) is not int or failed != 0
                or type(skipped) is not int or skipped != 0
                or "failures" in shards or "error" in response):
            raise RuntimeError(f"incomplete document index {operation}")

    def require_empty_for_initial_sync(self):
        # Prior accepted writes need a refresh to become search-visible. The
        # credential must see every document; this is not a writer fence.
        self.verify(require_durable_writes=True)
        self._require_complete_shards(self.backend._request("POST", "/_refresh"), "refresh")
        self.verify(require_durable_writes=True)
        # A segment replica can still lag after refresh. Only search primaries.
        response = self.backend._request(
            "POST", "/_search?allow_partial_search_results=false&search_pipeline=_none&preference=_primary",
            {"size": 0, "track_total_hits": True, "_source": False, "query": {"match_all": {}}},
        )
        self._require_complete_shards(response, "search")
        hits = response.get("hits")
        total = hits.get("total") if isinstance(hits, dict) else None
        if not isinstance(hits, dict) or not isinstance(total, dict):
            raise RuntimeError("incomplete document index search")
        count = total.get("value")
        if (response.get("timed_out") is not False
                or response.get("terminated_early", False) is not False
                or type(count) is not int or count < 0 or total.get("relation") != "eq"
                or hits.get("hits") != []):
            raise RuntimeError("incomplete document index search")
        self.verify(require_durable_writes=True)
        if count:
            raise ValueError("populated document index requires an operator Git checkpoint")

    def initialize(self):
        # The inherited per-document writer calls initialize; never auto-create.
        self.verify(require_durable_writes=True)

    def sync(self, items, *, principal):
        self.verify()
        self._planned = []
        try:
            counts = super().sync(items, principal=principal)
            if counts["stale"]:
                raise ValueError("Git sync would replay a stale document revision")
            for args in self._planned:
                super()._write(*args)
            return counts
        finally:
            self._planned = []

    def _write(self, ident, row, previous=None):
        self._planned.append((ident, row, previous))


class _GitDelta:
    """Keep path-based IDs across batches; explicitly withdraw a renamed path."""

    def __init__(self, repositories, arm, *, target=None):
        self.repositories = repositories
        self.arm = arm
        self.target = target

    def refresh(self, alias, ref, *, indexed_commit, **kwargs):
        snapshot = self.repositories.refresh(alias, self.target or ref, indexed_commit=indexed_commit, **kwargs)
        if snapshot.base_commit != indexed_commit:
            raise ValueError("configured Git checkpoint is unavailable")
        if self.target is not None and snapshot.target_commit != self.target:
            raise ValueError("recorded Git sync target is unavailable")
        files = []
        for item in snapshot.files:
            path = _text(item["path"], "Git document path", 1024)
            previous = item["previous_path"]
            if previous is not None:
                files.append({**item, "external_id": _text(previous, "previous Git document path", 1024),
                              "deleted": True})
                if item["deleted"]:
                    continue
            files.append({**item, "external_id": path})
        if len(files) > _MAX_ITEMS:
            raise ValueError("Git document sync item limit exceeded")
        plan = _hash([{**item, "content": sha256(item["content"]).hexdigest()} for item in files])
        self.arm(snapshot.target_commit, plan)
        return replace(snapshot, files=tuple(files))


@dataclass(frozen=True, eq=False)
class _SourceHandle:
    source_id: str


@dataclass(frozen=True)
class _Binding:
    handle: _SourceHandle
    grant: tuple[str, ...]
    token: str
    alias: str
    ref: str
    checkpoint: str | None
    config_identity: str
    authority: _DocumentAuthority
    reader: OpenSearchDocumentReader
    lock: Lock


class OpenSearchDocumentRuntime:
    """Bind the document registrar callbacks to configured native sources."""

    def __init__(self, backend, namespace, workspace, config, *, reserved_indexes=()):
        if not isinstance(backend, NativeOpenSearchVectorStore):
            raise TypeError("native OpenSearch backend required")
        namespace = _text(namespace, "namespace", 128)
        workspace = _text(workspace, "workspace", 128)
        self.scope = namespace, workspace
        _fields(config, ("repositories", "sources"),
                ("list_limit", "sync_state_dir", "expose_sync_status", "expose_sync_history"))
        self.expose_sync_status = config.get("expose_sync_status", False)
        if type(self.expose_sync_status) is not bool or (self.expose_sync_status and "sync_state_dir" not in config):
            raise ValueError("expose_sync_status must be boolean and requires sync_state_dir when enabled")
        self.expose_sync_history = config.get("expose_sync_history", False)
        if type(self.expose_sync_history) is not bool or (self.expose_sync_history and "sync_state_dir" not in config):
            raise ValueError("expose_sync_history must be boolean and requires sync_state_dir when enabled")
        self._sync_state_dir = None
        if "sync_state_dir" in config:
            state_path = Path(_text(config["sync_state_dir"], "sync state directory", 4096))
            if not state_path.is_absolute():
                raise ValueError("sync state directory must be absolute")
            self._sync_state_dir = state_path
        limit = config.get("list_limit", 20)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("list_limit must be an integer from 1 to 100")
        aliases, sources = config["repositories"], config["sources"]
        if (not isinstance(aliases, Mapping) or not 1 <= len(aliases) <= _MAX_SOURCES
                or not isinstance(sources, list) or not 1 <= len(sources) <= _MAX_SOURCES):
            raise ValueError("repositories and sources must be non-empty and bounded")
        paths = {}
        for alias, path in aliases.items():
            _text(alias, "repository alias", 128)
            if not Path(_text(path, "repository path", 4096)).is_absolute():
                raise ValueError("operator repository path must be absolute")
            paths[alias] = path
        if isinstance(reserved_indexes, str):
            raise ValueError("reserved_indexes must contain index names, not a string")
        used_indexes = {backend.index, backend.index + "-bsc", *reserved_indexes}
        used_sources = set()
        validated = []
        for entry in sources:
            _fields(entry, ("source_id", "alias", "ref", "index", "principal"), ("indexed_commit",))
            source_id = _text(entry["source_id"], "source id", 256)
            alias = _text(entry["alias"], "repository alias", 128)
            ref = _text(entry["ref"], "tracked ref", 512)
            if alias not in paths:
                raise ValueError("repository alias is not configured")
            if any(fragment in ref for fragment in ("..", "\\", "@{", "^", "~", ":")) or ref.startswith("-"):
                raise ValueError("invalid tracked ref")
            index = entry["index"]
            if not isinstance(index, str) or not _INDEX.fullmatch(index):
                raise ValueError("invalid concrete document index name")
            if index in used_indexes or source_id in used_sources:
                raise ValueError("document source id or index collision")
            used_indexes.add(index)
            used_sources.add(source_id)
            grant = entry["principal"]
            _fields(grant, _GRANT)
            grant = tuple(_text(grant[field], field, 256) for field in _GRANT)
            if grant[-1] != workspace:
                raise ValueError("document grant workspace must match authority workspace")
            identity = dict(zip(_IDENTITY, grant[1:], strict=True))
            token = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            _text(token, "document ACL principal", 256)
            checkpoint = entry.get("indexed_commit")
            if checkpoint is not None and (not isinstance(checkpoint, str) or not OID_RE.fullmatch(checkpoint)):
                raise ValueError("invalid configured Git checkpoint")
            validated.append((source_id, alias, ref, index, grant, token, checkpoint))

        self._repositories = ApprovedGitRepositories(paths, limits=GitLimits(
            max_paths=_MAX_ITEMS, max_blob_bytes=256_000, max_total_bytes=8_000_000,
        ))
        self._limit = limit
        self._sources = {}
        for source_id, alias, ref, index, grant, token, checkpoint in validated:
            client = copy(backend)
            client.index = index
            binding_hash = _hash(alias, str(self._repositories.aliases[alias]), ref, grant)
            authority = _DocumentAuthority(client, namespace, workspace, source_id, binding_hash)
            reader = OpenSearchDocumentReader(client, namespace, workspace, source_id)
            config_identity = _hash(backend.base_url, backend.index, index, authority.scope,
                                    paths[alias], binding_hash)
            self._sources[source_id] = _Binding(_SourceHandle(source_id), grant, token, alias, ref, checkpoint,
                                                config_identity, authority, reader, Lock())

    def _preflight(self, *, allow_missing):
        checks = [(source, *source.authority.verify(allow_missing=allow_missing))
                  for source in self._sources.values()]
        if len({cluster for _, cluster, _ in checks}) != 1:
            raise RuntimeError("OpenSearch document authority cluster changed")
        return checks

    def verify(self):
        """Read-only startup check for all configured indexes."""
        self._preflight(allow_missing=False)

    def initialize(self):
        """Verify all targets before provisioning any missing concrete index."""
        checks = self._preflight(allow_missing=True)
        if any(not exists and source.checkpoint is not None for source, _, exists in checks):
            raise ValueError("new document index cannot start from an indexed Git checkpoint")
        for source, cluster, exists in checks:
            if exists:
                continue
            authority = source.authority
            if authority.verify(allow_missing=True) != (cluster, False):
                raise RuntimeError("document index changed during initialization")
            authority.backend._request("PUT", "", {"settings": {"index": {"number_of_replicas": 0}},
                                                      "mappings": authority._mapping()}, allow_already_exists=True)
            if authority.verify()[0] != cluster:
                raise RuntimeError("OpenSearch document authority cluster changed")

    @staticmethod
    def _authorize(principal, source):
        if (source is None or not isinstance(principal, Principal) or not isinstance(principal.role, str)
                or principal.role not in ROLES
                or tuple(getattr(principal, key) for key in _GRANT) != source.grant):
            raise PermissionError("source is not configured or granted")
        return source

    def resolve_source(self, principal, source_id):
        source = self._sources.get(_text(source_id, "source id", 256))
        return self._authorize(principal, source).handle

    def _resolve_handle(self, principal, handle):
        source = self._sources.get(handle.source_id) if type(handle) is _SourceHandle else None
        if source is None or source.handle is not handle:
            raise PermissionError("source is not configured or granted")
        return self._authorize(principal, source)

    @staticmethod
    def _hits(source, size, filters):
        response = source.authority.backend._request("POST", "/_search?allow_partial_search_results=false", {
            "size": size, "track_total_hits": False, "_source": False,
            "sort": [{"external_id": "asc"}],
            "query": {"bool": {"filter": filters}},
        })
        try:
            hits = response["hits"]["hits"]
        except (KeyError, TypeError):
            raise RuntimeError("invalid document list response") from None
        if not complete_search_execution(response) or not isinstance(hits, list) or len(hits) > size:
            raise RuntimeError("invalid document list response")
        ids = []
        for hit in hits:
            ident = hit.get("_id") if isinstance(hit, dict) else None
            if (not isinstance(ident, str) or not _DOCUMENT.fullmatch(ident)
                    or hit.get("_index") != source.authority.backend.index or ident in ids):
                raise RuntimeError("invalid document list hit")
            ids.append(ident)
        return ids

    @staticmethod
    def _summary(ident, row):
        return {"document_id": ident, "title": row["title"], "mime_type": row["mime_type"],
                "source_revision": row["source_revision"]}

    def read_documents(self, principal, handle):
        source = self._resolve_handle(principal, handle)
        source.authority.verify()
        filters = [{"term": {key: value}} for key, value in source.authority.scope.items()]
        filters.extend(({"term": {"state": "active"}}, {"term": {"acl": source.token}}))
        candidates = self._hits(source, self._limit + 1, filters)
        rows = source.reader.read_by_ids(candidates[:self._limit], principal=source.token)
        source.authority.verify()
        return {"source_id": handle.source_id,
                "documents": [self._summary(_hash(*source.authority.scope.values(), row["external_id"]), row)
                              for row in rows],
                "truncated": len(candidates) > self._limit}

    def read_document(self, principal, handle, document_id):
        source = self._resolve_handle(principal, handle)
        if not isinstance(document_id, str) or not _DOCUMENT.fullmatch(document_id):
            raise ValueError("invalid document id")
        source.authority.verify()
        rows = source.reader.read_by_ids([document_id], principal=source.token)
        source.authority.verify()
        if not rows:
            raise LookupError("document is not visible")
        return {"source_id": handle.source_id, **self._summary(document_id, rows[0]), "content": rows[0]["content"]}

    @contextmanager
    def _locked_sync_journal(self, principal, source_id, *, checkpoint_history=False, require_existing_lock=False):
        handle = self.resolve_source(principal, source_id)
        source = self._resolve_handle(principal, handle)
        if principal.role not in {"read-write", "admin"}:
            raise PermissionError("source sync requires a native write credential")
        with source.lock:
            source.authority.verify()
            if self._sync_state_dir is None:
                raise ValueError("source sync requires an operator sync_state_dir")
            binding = _hash(source.config_identity, source.authority._identity)
            with maintain_git_sync(self._sync_state_dir, source.authority.backend.index, binding,
                                   history=checkpoint_history, require_existing_lock=require_existing_lock) as journal:
                yield source, journal, binding

    def read_sync_status(self, principal, source_id, *, require_existing_lock=False):
        """Read the current durable Git confirmation, not live document state."""
        with self._locked_sync_journal(principal, source_id,
                                       require_existing_lock=require_existing_lock) as (source, journal, _):
            receipt = journal.completed_receipt()
            source.authority.verify()
            return {"source_id": source.handle.source_id,
                    "confirmed_target_commit": receipt.target if receipt is not None else None}

    def read_sync_history(self, principal, source_id, *, require_existing_lock=False):
        """Return bounded verified plan receipts, not runs or live index contents.

        Trusted Python callers must pass a Principal authenticated by the native
        credential registry for this workspace, not one built from request data.
        A read-only transport requires the maintainer's existing lock file.
        """
        with self._locked_sync_journal(principal, source_id,
                                       require_existing_lock=require_existing_lock) as (source, journal, _):
            completed = journal.completed_history()
            source.authority.verify()
            return completed

    def sync_source(self, principal, source_id, *, checkpoint_history=False):
        """Run one bounded Git refresh; only a granted native writer may invoke it."""
        with self._locked_sync_journal(principal, source_id, checkpoint_history=checkpoint_history) as locked:
            return self._sync_locked(*locked)

    def _sync_locked(self, source, journal, binding):
        base = source.checkpoint
        saved = journal.read(durable_confirmation=True)
        replay = None
        if saved is None:
            if base is None:
                source.authority.require_empty_for_initial_sync()
        elif saved.phase == "pending":
            if base != saved.base:
                raise ValueError("pending Git sync requires its original configured checkpoint")
            replay = saved
        elif base != saved.target:
            if base != saved.base:
                raise ValueError("configured Git checkpoint must match the last confirmed target or its base")
            replay = saved

        armed = None

        def arm(target, plan):
            nonlocal armed
            if replay is not None and plan != replay.plan:
                raise ValueError("recorded Git sync plan changed; operator reconciliation required")
            armed = GitSyncCheckpoint(binding, base, target, plan, "pending")
            source.authority.verify(require_durable_writes=True)
            # Atomic journal replacement, fsync and readback precede any document PUT.
            journal.save(armed)

        delta = _GitDelta(self._repositories, arm, target=replay.target if replay else None)
        principal = dict(zip(_IDENTITY, source.grant[1:], strict=True))
        connector = LocalGitOpenSearchAdapter(delta, source.authority, alias=source.alias, **source.authority.scope,
                                              principal_scope=principal)
        counts = connector.sync(principal=principal, ref=source.ref, indexed_commit=base)
        if armed is None:
            raise RuntimeError("Git sync checkpoint was not armed")
        source.authority.verify(require_durable_writes=True)
        journal.save(replace(armed, phase="confirmed"))
        return {"source_id": source.handle.source_id, "target_commit": armed.target, **counts}
