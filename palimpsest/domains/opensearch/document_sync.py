"""Scoped OpenSearch-native synchronization for approved document snapshots.

This boundary accepts connector-produced items only; it never fetches sources or
opens SQLite. Source grants must already have been checked by the caller.
"""
from __future__ import annotations

import hashlib
import json

from palimpsest.knowledge_sources import chunk_text, extract_document

_MAX_ITEMS = 1000
_MAX_TEXT = 1_000_000
_MAX_REVISION = 4096


def _text(value, field, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ValueError(f"invalid {field}")
    return value


def _hash(*values):
    data = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class OpenSearchDocumentSync:
    """Synchronize one already-authorized source into a pinned OpenSearch index."""

    def __init__(self, backend, namespace, workspace, source_id):
        self.backend = backend
        self.namespace = _text(namespace, "namespace", 128)
        self.workspace = _text(workspace, "workspace", 128)
        self.source_id = _text(source_id, "source id", 256)
        self.scope = {"namespace": self.namespace, "workspace": self.workspace,
                      "source_id": self.source_id}
        self._identity = None

    def _mapping(self):
        return {"dynamic": "strict", "_meta": {"schema": "palimpsest-document-sync-v1", **self.scope},
                "properties": {"namespace": {"type": "keyword"},
                               "workspace": {"type": "keyword"},
                               "source_id": {"type": "keyword"},
                               "external_id": {"type": "keyword"},
                               "source_revision": {"type": "keyword"},
                               "revision_history": {"type": "keyword"},
                               "state": {"type": "keyword"}, "content": {"type": "text"},
                               "content_hash": {"type": "keyword"}, "title": {"type": "text"},
                               "chunks": {"type": "object", "enabled": False},
                               "mime_type": {"type": "keyword"}, "acl": {"type": "keyword"},
                               "metadata": {"type": "object", "enabled": False}}}

    def initialize(self):
        current = self.backend._request("GET", "", allow_not_found=True)
        if isinstance(current, dict) and current.get("status") == 404:
            created = self.backend._request("PUT", "", {"settings": {"index": {"number_of_replicas": 0}},
                                                           "mappings": self._mapping()}, allow_already_exists=True)
            if not isinstance(created, dict) or created.get("acknowledged") is not True:
                pass  # Exact mapping verification below also handles a concurrent create.
            current = self.backend._request("GET", "")
        if not isinstance(current, dict) or set(current) != {self.backend.index}:
            raise ValueError("document authority requires its exact concrete index")
        index = current[self.backend.index]
        mapping = index.get("mappings")
        settings = index.get("settings", {}).get("index", {})
        if (mapping != self._mapping() or index.get("aliases") != {}
                or not isinstance(settings.get("uuid"), str) or not settings["uuid"]):
            raise ValueError("document authority schema, scope or index identity mismatch")
        root = self.backend._request("GET", "/", root=True)
        cluster = root.get("cluster_uuid") if isinstance(root, dict) else None
        if (not isinstance(cluster, str) or not cluster or cluster == "_na_"
                or root.get("version", {}).get("distribution") != "opensearch"):
            raise ValueError("unverified OpenSearch document authority")
        identity = cluster, settings["uuid"]
        if self._identity is not None and self._identity != identity:
            raise RuntimeError("OpenSearch document authority identity changed")
        self._identity = identity

    def _read(self, ident, *, realtime=True):
        query = "" if realtime else "?realtime=false"
        doc = self.backend._request("GET", f"/_doc/{ident}{query}", allow_not_found=True)
        if (isinstance(doc, dict) and doc.get("found") is False
                and doc.get("_id") == ident and doc.get("_index") == self.backend.index
                and not {"_source", "fields", "error"}.intersection(doc)):
            return None
        row = doc.get("_source") if isinstance(doc, dict) else None
        if (not isinstance(doc, dict) or doc.get("_index") != self.backend.index or doc.get("_id") != ident
                or doc.get("found") is not True or not isinstance(row, dict)
                or any(row.get(k) != v for k, v in self.scope.items())
                or type(doc.get("_seq_no")) is not int or type(doc.get("_primary_term")) is not int
                or row.get("state") not in {"active", "withdrawn"}
                or not isinstance(row.get("source_revision"), str) or not row["source_revision"]
                or not isinstance(row.get("external_id"), str) or not row["external_id"]
                or ident != _hash(self.namespace, self.workspace, self.source_id, row["external_id"])
                or not isinstance(row.get("acl"), list) or not row["acl"]
                or any(not isinstance(grant, str) or not grant for grant in row["acl"])
                or not isinstance(row.get("revision_history"), list)
                or len(row["revision_history"]) > 10000
                or any(not isinstance(revision, str) or not revision
                       for revision in row["revision_history"])
                or len(set(row["revision_history"])) != len(row["revision_history"])
                or row["source_revision"] in row["revision_history"]
                or (row["state"] == "active" and
                    (not isinstance(row.get("content"), str) or not row["content"]
                     or not isinstance(row.get("title"), str) or not row["title"]
                     or not isinstance(row.get("mime_type"), str) or not row["mime_type"]
                     or not isinstance(row.get("metadata"), dict)
                     or row.get("chunks") != chunk_text(row["content"])
                     or row.get("content_hash") != _hash(row["content"], row["title"], row["mime_type"],
                                                         row["acl"], row["metadata"])))
                or (row["state"] == "withdrawn" and
                    (any(key in row for key in ("content", "chunks", "title", "metadata", "mime_type"))
                     or row.get("content_hash") != _hash("withdrawn", row["source_revision"], row["acl"])))):
            raise RuntimeError("invalid document authority readback")
        return doc

    def _write(self, ident, row, previous=None):
        self.initialize()
        if previous is None:
            path = f"/_create/{ident}?refresh=wait_for&wait_for_active_shards=all"
        else:
            path = (f"/_doc/{ident}?refresh=wait_for&wait_for_active_shards=all"
                    f"&if_seq_no={previous['_seq_no']}&if_primary_term={previous['_primary_term']}")
        result = self.backend._request("PUT", path, row, allow_conflict=True)
        self.backend._lifecycle_ack(result, ident, ("created",) if previous is None else ("updated",))
        saved = self._read(ident)
        if saved is None or saved["_source"] != row or saved["_seq_no"] != result.get("_seq_no"):
            raise RuntimeError("document sync write was not confirmed by readback")

    def sync(self, items, *, principal):
        if not isinstance(items, list) or len(items) > _MAX_ITEMS:
            raise ValueError("items must be a bounded list")
        _text(principal, "principal", 256)
        prepared, seen = [], set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("document item must be an object")
            external = _text(item.get("external_id"), "external id", 1024)
            if external in seen:
                raise ValueError("duplicate external id in sync batch")
            seen.add(external)
            revision = item.get("revision")
            deleted = item.get("deleted", False)
            if type(deleted) is not bool:
                raise ValueError("deleted must be boolean")
            if not isinstance(revision, str) or not revision or len(revision) > _MAX_REVISION:
                raise ValueError("revision is required and bounded")
            acl = item.get("acl")
            if (not isinstance(acl, list) or not acl or len(acl) > 256
                    or any(not isinstance(grant, str) or not grant for grant in acl)):
                raise ValueError("document ACL is required")
            if principal not in acl:
                raise PermissionError("syncing principal is not granted access to document")
            if deleted:
                content = title = mime = ""
                chunks = []
                metadata = {}
            else:
                content = item.get("content")
                if isinstance(content, bytes):
                    content = content.decode("utf-8", errors="strict")
                mime = _text(item.get("mime_type", "text/plain"), "mime type", 128)
                content = extract_document(content, mime)
                content = _text(content, "content", _MAX_TEXT)
                chunks = chunk_text(content)
                title = _text(item.get("title", external), "title", 512)
                metadata = item.get("metadata", {})
                if not isinstance(metadata, dict) or len(json.dumps(metadata, ensure_ascii=False)) > 32768:
                    raise ValueError("invalid document metadata")
            prepared.append((external, revision, deleted, content, title, mime, list(dict.fromkeys(acl)), metadata, chunks))

        counts = {"created": 0, "updated": 0, "unchanged": 0, "stale": 0, "deleted": 0}
        for external, revision, deleted, content, title, mime, acl, metadata, chunks in prepared:
            ident = _hash(self.namespace, self.workspace, self.source_id, external)
            previous = self._read(ident)
            old = previous["_source"] if previous else None
            if old and revision in old["revision_history"] and revision != old["source_revision"]:
                counts["stale"] += 1
                continue
            digest = _hash(content, title, mime, acl, metadata) if not deleted else _hash("withdrawn", revision, acl)
            if old and revision == old["source_revision"]:
                if old.get("content_hash") == digest and old.get("state") == ("withdrawn" if deleted else "active"):
                    # A timed-out PUT may be readable in realtime before its
                    # refresh=wait_for condition has been met. Do not confirm it
                    # as unchanged until the same document version is visible.
                    if self._read(ident, realtime=False) != previous:
                        raise RuntimeError("document replay lacks matching refresh-visible readback")
                    counts["unchanged"] += 1
                    continue
                raise ValueError("source revision replay has different content")
            if old and len(old["revision_history"]) >= 10000:
                raise ValueError("source revision history capacity exceeded")
            history = list(old["revision_history"]) if old else []
            if old:
                history.append(old["source_revision"])
            row = {**self.scope, "external_id": external, "source_revision": revision,
                   "revision_history": history, "state": "withdrawn" if deleted else "active",
                   "content_hash": digest, "acl": acl}
            if not deleted:
                row.update(content=content, title=title, mime_type=mime, metadata=metadata, chunks=chunks)
            self._write(ident, row, previous)
            counts["deleted" if deleted else "updated" if old else "created"] += 1
        return counts
