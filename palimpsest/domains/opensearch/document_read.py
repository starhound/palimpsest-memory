"""ACL- and lifecycle-checked reads from the document sync authority.

OpenSearch search results are candidate identities only. Every candidate is
fetched again by exact ID and checked against this reader's pinned scope before
any stored payload is returned.
"""
from __future__ import annotations

import hashlib
import json
import re

from palimpsest.opensearch_search_envelope import complete_search_execution

_MAX_QUERY = 4096
_MAX_CANDIDATES = 100
_ID = re.compile(r"[0-9a-f]{64}\Z")


def _hash(*values):
    data = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _bounded_text(value, field, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or "\x00" in value):
        raise ValueError(f"invalid {field}")
    return value


class OpenSearchDocumentReader:
    """Search one pinned namespace/workspace/source as an authorized principal."""

    def __init__(self, backend, namespace, workspace, source_id):
        self.backend = backend
        self.namespace = _bounded_text(namespace, "namespace", 128)
        self.workspace = _bounded_text(workspace, "workspace", 128)
        self.source_id = _bounded_text(source_id, "source id", 256)
        self.scope = {"namespace": self.namespace, "workspace": self.workspace,
                      "source_id": self.source_id}

    @staticmethod
    def _principal(principal):
        return _bounded_text(principal, "principal", 256)

    def _candidate_ids(self, query, limit, principal):
        response = self.backend._request("POST", "/_search?allow_partial_search_results=false", {
            "size": limit,
            "track_total_hits": False,
            "_source": False,
            "query": {"bool": {
                "must": [{"multi_match": {"query": query, "fields": ["title^2", "content"]}}],
                "filter": [{"term": {key: value}} for key, value in self.scope.items()]
                          + [{"term": {"state": "active"}}, {"term": {"acl": principal}}],
            }},
        })
        if not complete_search_execution(response):
            raise RuntimeError("incomplete document candidate search")
        try:
            hits = response["hits"]["hits"]
        except (TypeError, KeyError):
            raise RuntimeError("malformed document candidate response") from None
        if not isinstance(hits, list) or len(hits) > limit:
            raise RuntimeError("malformed document candidate response")
        result, seen = [], set()
        for hit in hits:
            ident = hit.get("_id") if isinstance(hit, dict) else None
            if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in seen:
                continue
            seen.add(ident)
            result.append(ident)
        return result

    def _authoritative_row(self, ident, principal):
        document = self.backend._request("GET", f"/_doc/{ident}", allow_not_found=True)
        if (not isinstance(document, dict) or document.get("found") is False):
            return None
        row = document.get("_source")
        if (document.get("_index") != self.backend.index or document.get("_id") != ident
                or document.get("found") is not True or not isinstance(row, dict)
                or any(row.get(key) != value for key, value in self.scope.items())
                or row.get("state") != "active"):
            return None
        external = row.get("external_id")
        revision = row.get("source_revision")
        history = row.get("revision_history")
        content, title, mime, metadata, acl = (row.get(key) for key in
                                                ("content", "title", "mime_type", "metadata", "acl"))
        if (not isinstance(external, str) or not external
                or _hash(self.namespace, self.workspace, self.source_id, external) != ident
                or not isinstance(revision, str) or not revision
                or not isinstance(history, list) or len(history) > 10000
                or any(not isinstance(item, str) or not item for item in history)
                or len(set(history)) != len(history) or revision in history
                or not isinstance(content, str) or not content
                or not isinstance(title, str) or not title
                or not isinstance(mime, str) or not mime
                or not isinstance(metadata, dict)
                or not isinstance(acl, list) or not acl or len(acl) > 256
                or any(not isinstance(grant, str) or not grant for grant in acl)):
            return None
        # The sync writer binds content, title, MIME type, ACL, and metadata.
        expected = _hash(content, title, mime, acl, metadata)
        if row.get("content_hash") != expected or principal not in acl:
            return None
        if not isinstance(row.get("chunks"), list):
            return None
        return dict(row)

    def read_by_ids(self, candidate_ids, *, principal):
        """Re-read candidate IDs from this exact scope; silently omit ineligible rows."""
        principal = self._principal(principal)
        if not isinstance(candidate_ids, (list, tuple)) or len(candidate_ids) > _MAX_CANDIDATES:
            raise ValueError("candidate IDs must be a bounded list")
        rows, seen = [], set()
        for ident in candidate_ids:
            if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in seen:
                continue
            seen.add(ident)
            row = self._authoritative_row(ident, principal)
            if row is not None:
                rows.append(row)
        return rows

    def search(self, query, *, principal, limit=20):
        """Return authorized current rows; index hits never supply returned content."""
        principal = self._principal(principal)
        query = _bounded_text(query, "query", _MAX_QUERY)
        if type(limit) is not int or not 1 <= limit <= _MAX_CANDIDATES:
            raise ValueError("limit must be an integer from 1 to 100")
        return self.read_by_ids(self._candidate_ids(query, limit, principal), principal=principal)
