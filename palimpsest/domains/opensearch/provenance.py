"""Native scoped evidence, source revalidation, and recall provenance for OpenSearch."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_authority import _ID
from palimpsest.opensearch_search_envelope import complete_search_execution
from palimpsest.temporal import aware_timestamp, instant_value, overlap_bounds

_RECALL_CANDIDATE_LIMIT = 100
_SOURCE_ID_FIELD = "evidence_source_id"
_LEGACY_SOURCE_ID = {"type": "keyword", "script": {"source": """
    def payload = params._source.get('payload');
    if (payload instanceof Map) {
        def sourceId = payload.get('source_id');
        if (sourceId instanceof String) emit(sourceId);
    }
"""}}


def source_binding(row: dict[str, Any], source_id: str, namespace: str, workspace: str) -> dict[str, Any]:
    content, revision = row.get("content"), row.get("revision")
    if (not isinstance(source_id, str) or not source_id
            or not isinstance(content, str) or type(revision) is not int or revision < 1
            or row.get("status") != "active" or row.get("id") != source_id
            or row.get("namespace") != namespace or row.get("workspace") != workspace):
        raise ValueError("authoritative source unavailable")
    return {"source_id": source_id, "source_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "source_version": str(revision)}


def _saved_binding(payload: dict[str, Any]) -> dict[str, Any]:
    return {"source_id": payload.get("source_id"), "source_hash": payload["provenance"].get("source_hash"),
            "source_version": payload["provenance"].get("source_version")}


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


class _EvidenceIntegrityError(RuntimeError):
    """A scoped evidence payload failed integrity validation."""


class _EvidenceAggregate(OpenSearchAggregate):
    """Keep the lookup key in the same CAS document as the verified evidence."""

    def _mapping(self) -> dict[str, Any]:
        mapping = super()._mapping()
        mapping["_meta"]["evidence_lookup"] = "source-id-v1"
        # Native record IDs are short. Historical append accepts arbitrary
        # references; don't let a long non-record reference break indexing.
        mapping["properties"][_SOURCE_ID_FIELD] = {"type": "keyword", "ignore_above": 8191}
        return mapping

    def _check_mapping(self, result: Any) -> str:
        if isinstance(result, dict) and set(result) == {self.backend.index}:
            index = result[self.backend.index]
            if isinstance(index, dict) and index.get("mappings") == super()._mapping():
                # Check all the usual concrete-index, alias and settings invariants.
                normalized = {self.backend.index: {**index, "mappings": self._mapping()}}
                return "legacy:" + super()._check_mapping(normalized)
        # Pin the layout with the index identity: adding a field in place would
        # otherwise leave preexisting documents silently absent from lookup.
        return "indexed:" + super()._check_mapping(result)

    @property
    def legacy(self) -> bool:
        if self._pin is None:
            raise RuntimeError("evidence index is not verified")
        return self._pin[1].startswith("legacy:")

    def _write(self, resource_id: str, row: dict[str, Any], previous: dict[str, Any] | None
               ) -> tuple[dict[str, Any], dict[str, Any]]:
        # create/_mutate have already pinned the layout. The base write
        # re-verifies it before sending the CAS and checking its readback.
        if not self.legacy:
            row = {**row, _SOURCE_ID_FIELD: row["payload"].get("source_id")}
        return super()._write(resource_id, row, previous)


class OpenSearchProvenanceService:
    """Store append-only evidence and CAS-updated lifecycle metadata in scoped docs."""

    def __init__(self, backend: Any, namespace: str, workspace: str):
        self.backend = backend
        self.aggregates = _EvidenceAggregate(backend, namespace, workspace)
        self.namespace = namespace
        self.workspace = workspace

    def initialize(self) -> None:
        self.aggregates.initialize()

    def append(self, evidence_id: str, *, content: str, source: str,
               provenance: dict[str, Any] | None = None, source_id: str | None = None,
               request_id: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip() or not isinstance(source, str) or not source.strip():
            raise ValueError("content and source are required")
        if provenance is None:
            provenance = {}
        if not isinstance(provenance, dict):
            raise ValueError("provenance must be an object")
        if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
            raise ValueError("invalid source id")
        payload = {"kind": "evidence", "content": content, "source": source,
                   "source_id": source_id, "provenance": provenance,
                   "evidence_digest": _sha([self.namespace, self.workspace, source, content, source_id, provenance]),
                   "status": "active", "stale_status": "current", "events": []}
        row = self.aggregates.create(evidence_id, payload, request_id=request_id)
        return self._public(row)

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        return {"id": row["resource_id"], "namespace": row["namespace"],
                "workspace": row["workspace"], "revision": row["revision"],
                "status": payload["status"], "created_at": row["created_at"],
                "updated_at": row["updated_at"], "stale_status": payload.get("stale_status", "unverifiable"),
                "review_status": payload.get("review_status", "unreviewed"),
                "immutable": True, "digest_verified": True}

    def _verified_row(self, evidence_id: str) -> dict[str, Any]:
        return self._verify_evidence(self.aggregates.get(evidence_id))

    def _verify_evidence(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = row['payload']
        if (payload.get('kind') != 'evidence' or not isinstance(payload.get('provenance'), dict)
                or not isinstance(payload.get('events'), list)
                or payload.get('status') not in ('active', 'closed')
                or payload.get('stale_status') not in ('current', 'superseded', 'unverifiable', 'revalidated')
                or payload.get('review_status', 'unreviewed') not in ('unreviewed', 'approved', 'rejected')
                or not isinstance(payload.get('review_events', []), list)
                or _sha([self.namespace, self.workspace, payload.get('source'), payload.get('content'),
                         payload.get('source_id'), payload.get('provenance')]) != payload.get('evidence_digest')):
            raise _EvidenceIntegrityError('evidence integrity verification failed')
        review_events = payload.get('review_events', [])
        seen_requests = set()
        for event in review_events:
            if (not isinstance(event, dict) or set(event) != {'request_id', 'decision', 'actor'}
                    or not isinstance(event.get('request_id'), str) or not event['request_id'].strip()
                    or event.get('decision') not in ('approved', 'rejected')
                    or not isinstance(event.get('actor'), str) or not event['actor'].strip()
                    or event['request_id'] in seen_requests):
                raise _EvidenceIntegrityError('evidence review history verification failed')
            seen_requests.add(event['request_id'])
        expected_review = review_events[-1]['decision'] if review_events else 'unreviewed'
        if payload.get('review_status', 'unreviewed') != expected_review:
            raise _EvidenceIntegrityError('evidence review status verification failed')
        return row

    def read(self, evidence_id: str, *, authoritative_source: dict[str, Any] | None = None) -> dict[str, Any]:
        row = self._verified_row(evidence_id)
        payload = row["payload"]
        if payload["status"] != "active" or payload.get("stale_status") not in ("current", "revalidated"):
            raise AggregateConflict("evidence is stale or unavailable")
        if authoritative_source is not None:
            if not isinstance(authoritative_source, dict):
                raise ValueError("authoritative source must be an object")
            binding = _saved_binding(payload)
            if binding != {key: authoritative_source.get(key) for key in binding}:
                raise AggregateConflict("authoritative source binding mismatch")
        result = {**self._public(row), "content": payload["content"], "source": payload["source"],
                  "source_id": payload.get("source_id"), "provenance": payload["provenance"],
                  "events": payload["events"], "review_status": payload.get("review_status", "unreviewed")}
        if "review_events" in payload:
            result["review_events"] = payload["review_events"]
        return result

    def _recall_candidates(self, bindings: dict[str, dict[str, Any]]):
        size = _RECALL_CANDIDATE_LIMIT + 1
        filters: list[dict[str, Any]] = [{"term": {key: value}} for key, value in self.aggregates.scope.items()]
        filters.append({"terms": {_SOURCE_ID_FIELD: sorted(bindings)}})
        query: dict[str, Any] = {"size": size, "track_total_hits": False,
                                "query": {"bool": {"filter": filters}},
                                "sort": [{"resource_id": "asc"}],
                                "_source": ["namespace", "workspace", "resource_id", "payload.source_id"]}
        if self.aggregates.legacy:
            # The v1 aggregate disabled payload indexing. Query an exact
            # derived keyword on that layout without rewriting legacy evidence.
            query["derived"] = {_SOURCE_ID_FIELD: _LEGACY_SOURCE_ID}
        try:
            result = self.backend._request("POST", "/_search?allow_partial_search_results=false", query)
        except RuntimeError as exc:
            if self.aggregates.legacy:
                raise RuntimeError("legacy evidence lookup requires OpenSearch derived-field search") from exc
            raise
        if not complete_search_execution(result):
            raise RuntimeError("OpenSearch evidence search was incomplete")
        envelope = result.get("hits")
        hits = envelope.get("hits") if isinstance(envelope, dict) else None
        if not isinstance(hits, list) or len(hits) > size:
            raise RuntimeError("invalid evidence search hits")
        candidates = {}
        previous = None
        for position, hit in enumerate(hits):
            src = hit.get("_source") if isinstance(hit, dict) else None
            if not isinstance(src, dict):
                raise RuntimeError("invalid evidence search identity")
            ident = src.get("resource_id")
            if (hit.get("_index") != self.backend.index or any(src.get(k) != v for k, v in self.aggregates.scope.items())
                    or not isinstance(ident, str) or hit.get("_id") != self.aggregates._doc_id(ident)
                    or (previous is not None and ident <= previous)):
                raise RuntimeError("invalid evidence search identity")
            previous = ident
            payload = src.get("payload", {})
            if not isinstance(payload, dict):
                raise RuntimeError("invalid evidence search projection")
            source_id = payload.get("source_id")
            if not isinstance(source_id, str) or source_id not in bindings:
                raise RuntimeError("unexpected evidence search source ID")
            if position < _RECALL_CANDIDATE_LIMIT:
                candidates[hit["_id"]] = (ident, source_id)
        return candidates, len(hits) == size

    def _recall_evidence(self, candidates):
        if not candidates:
            return
        result = self.backend._request("POST", "/_mget?realtime=true", {"ids": list(candidates)})
        docs = result.get("docs") if isinstance(result, dict) else None
        if (not isinstance(docs, list) or len(docs) != len(candidates)
                or any(not isinstance(doc, dict) for doc in docs)):
            raise RuntimeError("OpenSearch evidence readback was incomplete")
        for (doc_id, (ident, source_id)), doc in zip(candidates.items(), docs, strict=True):
            if doc.get("_id") != doc_id or doc.get("_index") != self.backend.index or "error" in doc:
                raise RuntimeError("invalid evidence readback identity")
            if doc.get("found") is False:
                if "_source" in doc or "fields" in doc:
                    raise RuntimeError("invalid evidence readback: missing document carries a body")
                continue
            if not self.aggregates._valid(doc, ident):
                raise RuntimeError("invalid scoped evidence readback")
            row = self._verify_evidence(doc["_source"])
            if (row["payload"].get("source_id") != source_id
                    or (not self.aggregates.legacy and row.get(_SOURCE_ID_FIELD) != source_id)):
                raise RuntimeError("evidence readback source ID mismatch")
            yield row, source_id

    def recall_graph(self, authority, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Return review references, not evidence bodies, verdicts, or ranking signals."""
        if (authority.namespace, authority.workspace) != (self.namespace, self.workspace):
            raise ValueError("provenance and authority scopes must match")
        bindings = {row["id"]: source_binding(row, row["id"], self.namespace, self.workspace) for row in rows}
        graph = {"version": "opensearch-source-provenance-v1", "edges": [], "truncated": False}
        if not bindings:
            return graph
        self.aggregates.verify()
        candidates, graph["truncated"] = self._recall_candidates(bindings)
        current_sources = {}
        edges = []
        for evidence, source_id in self._recall_evidence(candidates):
            payload = evidence["payload"]
            binding = bindings[source_id]
            if (payload["status"] != "active" or payload["stale_status"] not in ("current", "revalidated")
                    or payload.get("review_status", "unreviewed") == "rejected"
                    or _saved_binding(payload) != binding):
                continue
            if source_id not in current_sources:
                try:
                    current = authority._recall_current_source(source_id)
                    current_sources[source_id] = source_binding(current, source_id, self.namespace, self.workspace)
                except ValueError:
                    current_sources[source_id] = None
            if current_sources[source_id] != binding:
                continue
            edges.append({"relation": "evidence_for",
                          "record": {"id": source_id, "revision": int(binding["source_version"]),
                                     "content_sha256": binding["source_hash"]},
                          "evidence": {"id": evidence["resource_id"], "revision": evidence["revision"],
                                       "stale_status": payload["stale_status"],
                                       "review_status": payload.get("review_status", "unreviewed")}})
        self.aggregates.verify()
        return {**graph, "edges": edges}

    @staticmethod
    def _eligible_temporal_bindings(authority, ident, bindings, *, point, start, end):
        if not _ID.fullmatch(ident):
            return set()
        authority.verify()
        doc, = authority._recall_docs([ident], include_history=True)
        authority.verify()
        if doc['found'] is False:
            return set()  # _recall_docs already validated the miss.
        if not authority._current(doc, ident, active_only=False):
            raise RuntimeError('invalid temporal authority readback')
        row = doc['_source']
        if row['state'] not in {'active', 'revision_deleted'} or authority._record_expired(row):
            return set()
        selected = {}
        for item in authority._temporal_revisions(row):
            version = str(item['revision'])
            if version in bindings:
                # Duplicate retained revisions are ambiguous, even if only one
                # of them has the expected digest or overlaps the selector.
                selected[version] = None if version in selected else item
        return {version for version, item in selected.items() if item is not None
                and authority._revision_recallable(row, item['revision'])
                and authority._temporal_eligible(item, point, start, end)
                and hashlib.sha256(item['content'].encode('utf-8')).hexdigest() == bindings[version]}

    def _recall_temporal_graph(self, authority, rows: list[dict[str, Any]], *,
                               as_of=None, overlap_start=None, overlap_end=None) -> dict[str, Any]:
        """Join selected temporal rows to reference-only evidence; not a body-read grant.

        Time selectors apply to memory validity, not the evidence creation time.
        All revisions of one record share one realtime authority read and expiry
        check. These checks do not make a snapshot across records or indices.
        The existing source-ID index bounds discovery, so other revisions of the
        same ID can consume the candidate budget; report that as truncation.
        """
        if (authority.namespace, authority.workspace) != (self.namespace, self.workspace):
            raise ValueError("provenance and authority scopes must match")
        bounds = overlap_bounds(overlap_start, overlap_end, as_of)
        point = None
        if as_of is not None:
            point = instant_value(aware_timestamp(as_of, 'as_of').isoformat())
        elif bounds is None:
            raise ValueError("explicit temporal selector required")
        start, end = (instant_value(bound) for bound in bounds) if bounds else (None, None)
        if len(rows) > _RECALL_CANDIDATE_LIMIT:
            raise ValueError("too many temporal rows")

        bindings: dict[str, dict[str, str]] = {}
        for row in rows:
            binding = source_binding(row, row["id"], self.namespace, self.workspace)
            revisions = bindings.setdefault(binding["source_id"], {})
            version, digest = binding["source_version"], binding["source_hash"]
            if revisions.setdefault(version, digest) != digest:
                raise ValueError("conflicting temporal revision bindings")

        graph = {"version": "opensearch-temporal-source-provenance-v1", "edges": [], "truncated": False}
        if not bindings:
            return graph
        self.aggregates.verify()
        candidates, graph["truncated"] = self._recall_candidates(bindings)
        # Complete scoped, realtime evidence readback before checking authority.
        evidence_rows = list(self._recall_evidence(candidates))
        self.aggregates.verify()
        eligible = {}
        for evidence, source_id in evidence_rows:
            payload = evidence["payload"]
            if (payload["status"] != "active" or payload["stale_status"] not in ("current", "revalidated")
                    or payload.get("review_status", "unreviewed") == "rejected"):
                continue
            saved = _saved_binding(payload)
            version, digest = saved["source_version"], saved["source_hash"]
            if not isinstance(version, str) or version not in bindings[source_id] or bindings[source_id][version] != digest:
                continue
            if source_id not in eligible:
                eligible[source_id] = self._eligible_temporal_bindings(
                    authority, source_id, bindings[source_id], point=point, start=start, end=end)
            if version in eligible[source_id]:
                graph["edges"].append({"relation": "evidence_for",
                    "record": {"id": source_id, "revision": int(version), "content_sha256": digest},
                    "evidence": {"id": evidence["resource_id"], "revision": evidence["revision"],
                                 "stale_status": payload["stale_status"],
                                 "review_status": payload.get("review_status", "unreviewed")}})
        return graph

    def _recall_temporal_references(self, authority, rows: list[dict[str, Any]], *,
                                    as_of=None, overlap_start=None, overlap_end=None,
                                    include_status: bool = False) -> dict[str, Any]:
        """Project the completed private join without changing the selected rows.

        Neither a match nor its discovery truncation is safe for caller-facing
        use without a separate trusted reference-visibility policy.
        """
        graph = self._recall_temporal_graph(authority, rows, as_of=as_of,
                                            overlap_start=overlap_start, overlap_end=overlap_end)
        evidence_fields = ('id', 'revision', 'stale_status', 'review_status') if include_status else ('id', 'revision')
        edges = [{"record": {key: edge["record"][key] for key in ("id", "revision", "content_sha256")},
                  "evidence": {key: edge["evidence"][key] for key in evidence_fields}}
                 for edge in graph["edges"]]
        return {"edges": edges, "truncated": graph["truncated"]}

    def recall_temporal_evidence_references(self, authority, rows: list[dict[str, Any]], *,
                                            as_of=None, overlap_start=None, overlap_end=None) -> dict[str, Any]:
        """Policy-gated evidence references for already-recalled retained revisions.

        Visibility policy ``already-recalled-revision-v1``: a caller may learn that a
        reference exists for a revision it already recalled at this selector, in this
        scope and with this read credential. No body, source locator, provenance
        payload, verdict text, or body digest is ever returned; ``bodies`` is False
        so a reader cannot mistake this for a body-read grant. Rejected, closed,
        stale, expired or revision-mismatched evidence yields no edge, and discovery
        overflow fails closed with no edges plus ``truncated`` so absence never
        implies there is no evidence. Not a cross-record snapshot.
        """
        projection = self._recall_temporal_references(authority, rows, as_of=as_of,
                                                      overlap_start=overlap_start, overlap_end=overlap_end,
                                                      include_status=True)
        return {'version': 'opensearch-temporal-evidence-references-v1',
                'policy': 'already-recalled-revision-v1', 'bodies': False, **projection}

    def _scoped_id_pages(self, after: str | None = None, *, exact: bool = False):
        self.aggregates.verify()
        cursor = after
        size = 500
        expected_total = None
        seen = 0
        while True:
            query = {"size": size, "query": {"bool": {"filter": [
                {"term": {"namespace": self.namespace}}, {"term": {"workspace": self.workspace}}]}},
                "sort": [{"resource_id": "asc"}], "_source": ["namespace", "workspace", "resource_id"]}
            if exact:
                query["track_total_hits"] = True
            if cursor is not None:
                query["search_after"] = [cursor]
            response = self.backend._request("POST", "/_search?allow_partial_search_results=false", query)
            if not complete_search_execution(response):
                raise RuntimeError("OpenSearch evidence enumeration search was incomplete")
            envelope = response.get("hits")
            hits = envelope.get("hits") if isinstance(envelope, dict) else None
            if not isinstance(hits, list) or len(hits) > size:
                raise RuntimeError("invalid or oversized evidence enumeration search page")
            if exact:
                # search_after advances the page, not the total query match count.
                # This detects count drift, but is not a snapshot of the index.
                total = envelope.get("total")
                if (not isinstance(total, dict) or total.get("relation") != "eq"
                        or type(total.get("value")) is not int or total["value"] < 0):
                    raise RuntimeError("missing exact evidence enumeration search total")
                if expected_total is None:
                    expected_total = total["value"]
                if total["value"] != expected_total or len(hits) != min(size, expected_total - seen):
                    raise RuntimeError("evidence enumeration search count mismatch")
                seen += len(hits)
            ids = []
            for hit in hits:
                src = hit.get("_source") if isinstance(hit, dict) else None
                if (not isinstance(src, dict) or hit.get("_index") != self.backend.index
                        or src.get("namespace") != self.namespace or src.get("workspace") != self.workspace
                        or not isinstance(src.get("resource_id"), str)
                        or hit.get('_id') != self.aggregates._doc_id(src['resource_id'])
                        or hit.get('sort') != [src['resource_id']]
                        or (cursor is not None and src["resource_id"] <= cursor)):
                    raise RuntimeError("evidence enumeration scope mismatch")
                cursor = src["resource_id"]
                ids.append(cursor)
            yield ids
            if len(hits) < size:
                return

    def list(self, *, limit: int = 50, after: str | None = None,
             include_ineligible: bool = False) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 500 or type(include_ineligible) is not bool:
            raise ValueError("invalid evidence list limit or lifecycle selector")
        rows = []
        for page in self._scoped_id_pages(after):
            for ident in page:
                current = self._verified_row(ident)
                payload = current['payload']
                if len(rows) <= limit and (include_ineligible or (payload['status'] == 'active'
                                          and payload['stale_status'] in ('current', 'revalidated'))):
                    rows.append(self._public(current))
            if len(rows) > limit:
                break
        more = len(rows) > limit
        rows = rows[:limit]
        return {"results": rows, "next_after": rows[-1]["id"] if more and rows else None,
                "content_included": False, "provenance_included": False}

    def verify(self) -> dict[str, Any]:
        checked = 0
        invalid = []
        for page in self._scoped_id_pages(exact=True):
            for ident in page:
                try:
                    self._verified_row(ident)
                except _EvidenceIntegrityError:
                    invalid.append(ident)
                checked += 1
        return {"valid": not invalid, "count": checked, "invalid_ids": invalid,
                "content_included": False}

    def stale_revalidate(self, evidence_id: str, *, source_ref: str | None = None,
                         source_hash: str | None = None, source_version: str | None = None,
                         request_id: str) -> dict[str, Any]:
        if not (source_ref or source_hash or source_version):
            raise ValueError("source reference, hash, or version is required")
        row = self._verified_row(evidence_id)
        payload = row["payload"]
        if payload["status"] != "active":
            raise AggregateConflict("evidence is not active")
        prior = {"source": payload["source"], "provenance": payload["provenance"]}
        p = prior["provenance"]
        binding_hash = p.get("source_hash")
        binding_version = p.get("source_version")
        ref_conflict = bool(source_ref and prior["source"] and source_ref != prior["source"])
        if source_hash:
            if not binding_hash:
                outcome = "unverifiable"
            elif source_hash != binding_hash:
                outcome = "superseded"
            elif ref_conflict:
                outcome = "unverifiable"
            else:
                outcome = "revalidated"
        elif source_version:
            if not binding_version:
                outcome = "unverifiable"
            elif source_version != binding_version:
                outcome = "superseded"
            elif ref_conflict:
                outcome = "unverifiable"
            else:
                outcome = "revalidated"
        else:
            outcome = "unverifiable"
        result = {"id": evidence_id, "outcome": outcome, "eligible": outcome == "revalidated",
                  "stale_suppressed": outcome != "revalidated", "policy_version": "stale-revalidation-v2"}
        digest = _sha([source_ref, source_hash, source_version, result])
        old = self.aggregates.get(evidence_id)
        payload = old["payload"]
        for event in payload["events"]:
            if event["request_id"] == request_id:
                if event["digest"] != digest:
                    raise AggregateConflict("request id is already bound")
                return event["result"]
        if payload["status"] != "active":
            raise AggregateConflict("evidence is not active")
        event = {"request_id": request_id, "digest": digest, "result": result,
                 "source_ref": source_ref, "source_hash": source_hash,
                 "source_version": source_version, "event_type": "stale_revalidation"}
        updated = {**payload, "stale_status": outcome, "events": [*payload["events"], event]}
        self.aggregates.update(evidence_id, expected_revision=old["revision"],
                               changes=updated, request_id=request_id)
        return result

    def review(self, evidence_id: str, *, decision: str, request_id: str, actor: str) -> dict[str, Any]:
        """Record an explicit, idempotent reviewer decision in the evidence aggregate."""
        if decision not in ("approved", "rejected"):
            raise ValueError("review decision must be approved or rejected")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("review request id is required")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("authenticated reviewer identity is required")
        old = self._verified_row(evidence_id)
        payload = old["payload"]
        for event in payload.get("review_events", []):
            if event["request_id"] == request_id:
                if event["decision"] != decision or event["actor"] != actor:
                    raise AggregateConflict("review request id is already bound")
                return self._public(old)
        if payload["status"] != "active":
            raise AggregateConflict("closed evidence cannot be reviewed")
        if payload.get("review_status", "unreviewed") != "unreviewed":
            raise AggregateConflict("evidence already has a final review decision")
        event = {"request_id": request_id, "decision": decision, "actor": actor}
        changes = {**payload, "review_status": decision,
                   "review_events": [*payload.get("review_events", []), event]}
        row = self.aggregates.update(evidence_id, expected_revision=old["revision"],
                                     changes=changes, request_id=request_id)
        return self._public(row)

    def close(self, evidence_id: str, *, request_id: str) -> dict[str, Any]:
        old = self.aggregates.get(evidence_id)
        if old["payload"]["status"] == "closed":
            return self._public(old)
        payload = {**old["payload"], "status": "closed"}
        row = self.aggregates.update(evidence_id, expected_revision=old["revision"],
                                     changes=payload, request_id=request_id)
        return self._public(row)
