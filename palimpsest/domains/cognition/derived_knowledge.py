"""Opt-in, source-revision-bound derived knowledge ledger.

The aggregate is a derived cache, never authority. Reads revalidate every
source against current authoritative revision and validity before release.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections import OrderedDict

from palimpsest.opensearch_aggregate import AggregateNotFound


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


class DerivedKnowledge:
    """Persist summaries with exact source selectors and bounded reconciliation."""

    def __init__(self, authority, ledger, *, max_scan=100, review_verifier=None):
        if (authority.namespace, authority.workspace) != (ledger.namespace, ledger.workspace):
            raise ValueError("derived knowledge scopes must match")
        if type(max_scan) is not int or not 1 <= max_scan <= 1000:
            raise ValueError("max_scan must be 1 through 1000")
        if review_verifier is not None and not callable(review_verifier):
            raise TypeError("review_verifier must be callable")
        self.authority, self.ledger, self.max_scan = authority, ledger, max_scan
        self.review_verifier = review_verifier

    def _source(self, ident, revision):
        if type(revision) is not int or revision < 1:
            raise ValueError("source revision must be positive")
        doc = self.authority._read(ident)
        if doc is None:
            raise ValueError("source unavailable")
        row = doc["_source"]
        if (row.get("state") != "active" or row.get("revision") != revision
                or self.authority._record_expired(row)
                or not self.authority._revision_recallable(row, revision)):
            raise ValueError("source revision is stale or withheld")
        return {"id": ident, "revision": revision,
                "content_sha256": hashlib.sha256(row["content"].encode()).hexdigest(),
                "valid_from": row.get("valid_from"), "valid_to": row.get("valid_to")}

    def synthesize(self, title, sources, text, *, reviewed=False, review_evidence=None):
        if not isinstance(title, str) or not title.strip() or not isinstance(text, str) or not text.strip():
            raise ValueError("title and summary text are required")
        if type(reviewed) is not bool or not isinstance(sources, (list, tuple)) or not sources:
            raise ValueError("at least one source and a boolean review state are required")
        dependencies = [self._source(ident, revision) for ident, revision in sources]
        if len({(x["id"], x["revision"]) for x in dependencies}) != len(dependencies):
            raise ValueError("duplicate source revision")
        if reviewed:
            if (self.review_verifier is None or not isinstance(review_evidence, dict)
                    or set(review_evidence) != {"id", "revision"}
                    or not isinstance(review_evidence["id"], str) or not review_evidence["id"]
                    or type(review_evidence["revision"]) is not int or review_evidence["revision"] < 1
                    or self.review_verifier(dict(review_evidence), dependencies) is not True):
                raise PermissionError("trusted review evidence is required")
        elif review_evidence is not None:
            raise ValueError("review evidence is only valid for a reviewed fact")
        ident = "derived-" + uuid.uuid4().hex
        payload = {"kind": "reviewed_fact" if reviewed else "summary", "title": title,
                   "text": text, "dependencies": dependencies, "content_sha256": _digest(text)}
        if reviewed:
            payload["review_evidence"] = dict(review_evidence)
        return self.ledger.create(ident, payload, request_id="derive-" + uuid.uuid4().hex)

    def read(self, ident):
        try:
            record = self.ledger.get(ident)
        except AggregateNotFound:
            return None
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return None
        dependencies = payload.get("dependencies")
        text = payload.get("text")
        digest = payload.get("content_sha256")
        if (payload.get("withheld") or payload.get("kind") not in {"summary", "reviewed_fact"}
                or not isinstance(text, str) or not text
                or not isinstance(digest, str) or _digest(text) != digest
                or not isinstance(dependencies, list) or not dependencies):
            return None
        seen = set()
        try:
            for dependency in dependencies:
                if (not isinstance(dependency, dict)
                        or set(dependency) != {"id", "revision", "content_sha256", "valid_from", "valid_to"}
                        or not isinstance(dependency["id"], str) or not dependency["id"]
                        or type(dependency["revision"]) is not int or dependency["revision"] < 1
                        or not isinstance(dependency["content_sha256"], str)):
                    return None
                exact = (dependency["id"], dependency["revision"])
                if exact in seen:
                    return None
                seen.add(exact)
                current = self._source(*exact)
                if current != dependency:
                    return None
        except (KeyError, TypeError, ValueError):
            return None
        if payload.get("kind") == "reviewed_fact":
            evidence = payload.get("review_evidence")
            if (self.review_verifier is None or not isinstance(evidence, dict)
                    or set(evidence) != {"id", "revision"}
                    or not isinstance(evidence["id"], str) or not evidence["id"]
                    or type(evidence["revision"]) is not int or evidence["revision"] < 1
                    or self.review_verifier(dict(evidence), dependencies) is not True):
                return None
        elif "review_evidence" in payload:
            return None
        return record

    def reconcile(self, resource_ids, *, after=None):
        """Reconcile caller-enumerated IDs; never scans beyond max_scan."""
        if not isinstance(resource_ids, (list, tuple)) or any(not isinstance(x, str) for x in resource_ids):
            raise ValueError("resource_ids must be a sequence of IDs")
        ordered = sorted(set(resource_ids))
        if after is not None:
            ordered = [ident for ident in ordered if ident > after]
        batch = ordered[:self.max_scan]
        invalidated = 0
        for ident in batch:
            try:
                row = self.ledger.get(ident)
            except AggregateNotFound:
                continue
            if (row["payload"].get("kind") in {"summary", "reviewed_fact"}
                    and not row["payload"].get("withheld")
                    and not (row["payload"].get("kind") == "reviewed_fact"
                             and self.review_verifier is None)
                    and self.read(ident) is None):
                self.ledger.update(ident, expected_revision=row["revision"],
                                   changes={"withheld": True}, request_id="invalidate-" + uuid.uuid4().hex)
                invalidated += 1
        return {"scanned": len(batch), "invalidated": invalidated,
                "has_more": len(ordered) > len(batch),
                "next_after": batch[-1] if len(ordered) > len(batch) and batch else None,
                "backup_erasure_claimed": False}

    def reconcile_pending(self, *, after=None):
        """Enumerate ledger records and reconcile one bounded restart-safe page."""
        page = self.ledger.list(limit=self.max_scan, after=after)
        ids = [row["resource_id"] for row in page["results"]
               if isinstance(row.get("payload"), dict)
               and row["payload"].get("kind") in {"summary", "reviewed_fact"}]
        result = self.reconcile(ids)
        return {**result, "enumerated": len(page["results"]),
                "has_more": page["has_more"],
                "next_after": page["next_after"],
                "backup_erasure_claimed": False}

    def forget(self, ident):
        row = self.ledger.get(ident)
        self.ledger.update(ident, expected_revision=row["revision"],
                           changes={"withheld": True, "text": None, "forget_receipt": "ledger-withheld"},
                           request_id="forget-derived-" + uuid.uuid4().hex)
        return {"status": "withheld_from_ledger", "backup_erasure_claimed": False}


class DerivedKnowledgeConsumer:
    """Bounded opt-in projection cache; every delivery reauthorizes its ledger row."""

    def __init__(self, knowledge, *, enabled=False, max_entries=128):
        if type(enabled) is not bool:
            raise ValueError("enabled must be boolean")
        if type(max_entries) is not int or not 1 <= max_entries <= 4096:
            raise ValueError("max_entries must be 1 through 4096")
        self.knowledge = knowledge
        self.enabled = enabled
        self.max_entries = max_entries
        self._cache = OrderedDict()
        self.cache_hits = 0

    @property
    def cache_size(self):
        return len(self._cache)

    def read(self, ident):
        if not self.enabled:
            return None
        record = self.knowledge.read(ident)
        scope = self.knowledge.ledger.scope
        if record is None:
            for key in tuple(self._cache):
                if key[2] == ident and key[:2] == (scope["namespace"], scope["workspace"]):
                    del self._cache[key]
            return None
        payload = record["payload"]
        key = (scope["namespace"], scope["workspace"], ident, record["revision"],
               tuple((d["id"], d["revision"]) for d in payload["dependencies"]))
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.cache_hits += 1
            return dict(cached)
        projection = {"id": ident, "revision": record["revision"], "kind": payload["kind"],
                      "title": payload["title"], "text": payload["text"],
                      "dependencies": [dict(item) for item in payload["dependencies"]]}
        self._cache[key] = projection
        while len(self._cache) > self.max_entries:
            self._cache.popitem(last=False)
        return dict(projection)

    def reconcile(self, resource_ids):
        result = self.knowledge.reconcile(resource_ids)
        for ident in resource_ids:
            self.read(ident)
        return result

    def reconcile_pending(self, *, after=None):
        result = self.knowledge.reconcile_pending(after=after)
        for ident in {key[2] for key in tuple(self._cache)}:
            self.read(ident)
        return result

    def forget(self, ident):
        result = self.knowledge.forget(ident)
        self.read(ident)
        return result