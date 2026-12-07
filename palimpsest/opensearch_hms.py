"""OpenSearch-native typed BSC records, subordinate to active authority evidence.

Wiring contract: construct ``OpenSearchBSC(authority)`` for the already
initialized OpenSearchAuthority and call ``write(memory_id)`` after a source
write. Recall always proposes candidates through that authority and accepts a
typed record only when its scope, current revision, and exact source-content
digest still match. This index is derived and never an admission authority.
"""
from __future__ import annotations

import base64
import copy
import hashlib

from . import holographic
from .bsc_association import MAX_CANDIDATES, _field
from .bsc_association import VERSION as ASSOCIATION_VERSION
from .bsc_association import _atom as association_atom
from .bsc_sequence import VERSION as SEQUENCE_VERSION
from .bsc_sequence import encode as encode_sequence
from .bsc_sequence import parse as parse_sequence
from .native_search_backends import _index_name


class OpenSearchBSC:
    """Typed BSC cache in a separate OpenSearch index for one authority scope."""

    def __init__(self, authority):
        self.authority = authority
        source = authority.backend
        self.index = _index_name(source.index + "-bsc")
        self.backend = copy.copy(source)
        self.backend.index = self.index
        self.backend.dimension = 1


    def _mapping(self):
        return {"mappings": {
            "dynamic": "strict", "_meta": {"schema": "palimpsest-bsc-v1", **self.authority.scope}, "properties": {
                "namespace": {"type": "keyword"}, "workspace": {"type": "keyword"},
                "source_id": {"type": "keyword"}, "source_revision": {"type": "integer"},
                "source_sha256": {"type": "keyword"}, "kind": {"type": "keyword"},
                "bsc_version": {"type": "keyword"},
                "binding": {"type": "binary"}, "value_vector": {"type": "binary"},
                "payload_sha256": {"type": "keyword"},
            },
        }}

    def _verify(self):
        result = self.backend._request("GET", "", allow_not_found=True)
        if (isinstance(result, dict) and result.get("status") == 404
                and isinstance(result.get("error"), dict)
                and result["error"].get("type") == "index_not_found_exception"):
            return False
        index = result.get(self.index) if isinstance(result, dict) and set(result) == {self.index} else None
        if not isinstance(index, dict) or index.get("aliases") != {} or index.get("mappings") != self._mapping()["mappings"]:
            raise ValueError("incompatible typed OpenSearch BSC mapping")
        return True

    def initialize(self):
        if not self._verify():
            created = self.backend._request("PUT", "", self._mapping(), allow_already_exists=True)
            if not isinstance(created, dict) or not self._verify():
                raise RuntimeError("OpenSearch BSC index creation was not acknowledged")

    @staticmethod
    def _bytes(vector):
        return base64.b64encode(vector.to_bytes(holographic.DEFAULT_DIMENSIONS // 8, "big")).decode("ascii")

    @staticmethod
    def _key(source_id, revision):
        return hashlib.sha256(f"{source_id}:{revision}".encode()).hexdigest()

    def write(self, memory_id):
        """Write typed representations only for the inspected active revision."""
        row = self.authority.inspect(memory_id)
        content = row["content"]
        digest = hashlib.sha256(content.encode()).hexdigest()
        record = {"namespace": self.authority.namespace, "workspace": self.authority.workspace,
                  "source_id": memory_id, "source_revision": row["revision"],
                  "source_sha256": digest}
        sequence = parse_sequence(content)
        if sequence is not None:
            binding, value_vector = encode_sequence(*sequence)
            record.update(kind="sequence",
                          bsc_version=SEQUENCE_VERSION, binding=self._bytes(binding),
                          value_vector=self._bytes(value_vector))
        else:
            parsed = content.split(" | ")
            if len(parsed) != 3:
                raise ValueError("source is not an explicit BSC association or sequence")
            try:
                subject, relation, value = [_field(part) for part in parsed]
            except ValueError:
                raise ValueError("source is not an explicit BSC association or sequence") from None
            key = holographic.bind(association_atom("subject", subject), association_atom("relation", relation))
            value_vector = association_atom("value", value)
            binding = holographic.bind(key, value_vector)
            record.update(kind="association",
                          bsc_version=ASSOCIATION_VERSION, binding=self._bytes(binding),
                          value_vector=self._bytes(value_vector))
        payload = record["binding"] + record["value_vector"]
        record["payload_sha256"] = hashlib.sha256(payload.encode()).hexdigest()
        self.initialize()
        doc_id = self._key(memory_id, row["revision"])
        response = self.backend._request("PUT", "/_doc/" + doc_id + "?refresh=wait_for&wait_for_active_shards=all", record)
        self.backend._lifecycle_ack(response, doc_id, ("created", "updated"))
        saved = self.backend._request("GET", "/_doc/" + doc_id)
        if saved.get("_source") != record:
            raise RuntimeError("OpenSearch BSC write readback mismatch")
        return {"id": doc_id, "source_id": memory_id, "revision": row["revision"], "kind": record["kind"]}

    def _typed(self, source):
        if not self._verify():
            return None
        doc_id = self._key(source["id"], source["revision"])
        doc = self.backend._request("GET", "/_doc/" + doc_id, allow_not_found=True)
        if (not isinstance(doc, dict) or doc.get("found") is not True or doc.get("_id") != doc_id
                or doc.get("_index") != self.index or not isinstance(doc.get("_source"), dict)):
            return None
        row = doc.get("_source", {})
        digest = hashlib.sha256(source["content"].encode()).hexdigest()
        if (row.get("namespace") != self.authority.namespace or row.get("workspace") != self.authority.workspace
                or row.get("source_id") != source["id"] or row.get("source_revision") != source["revision"]
                or row.get("source_sha256") != digest):
            return None
        try:
            binding = base64.b64decode(row["binding"], validate=True)
            value_vector = base64.b64decode(row["value_vector"], validate=True)
            expected_bytes = holographic.DEFAULT_DIMENSIONS // 8
            if len(binding) != expected_bytes or len(value_vector) != expected_bytes:
                return None
            if hashlib.sha256((row["binding"] + row["value_vector"]).encode()).hexdigest() != row.get("payload_sha256"):
                return None
            binding, value_vector = int.from_bytes(binding, "big"), int.from_bytes(value_vector, "big")
        except (KeyError, ValueError, TypeError):
            return None
        return row, binding, value_vector

    _candidate_limit = min(MAX_CANDIDATES, 20)

    def _candidates(self, query, *, prefetch):
        return self.authority.search(query, self._candidate_limit, prefetch=prefetch)

    def _still_current(self, rows):
        current = []
        for row in rows:
            try:
                admitted = self.authority.inspect(row["id"])
            except ValueError:
                continue
            if (admitted.get("revision") == row.get("revision")
                    and admitted.get("content") == row.get("content")
                    and admitted.get("namespace") == self.authority.namespace
                    and admitted.get("workspace") == self.authority.workspace):
                current.append(row)
        return current

    def recall_association(self, subject, relation, limit=5, *, prefetch=False):
        subject, relation = _field(subject), _field(relation)
        if type(limit) is not int or not 1 <= limit <= 32 or type(prefetch) is not bool:
            raise ValueError("invalid association recall options")
        results = []
        for source in self._candidates(subject + " " + relation, prefetch=prefetch):
            parts = source["content"].split(" | ")
            if len(parts) != 3 or parts[:2] != [subject, relation]:
                continue
            try:
                value = _field(parts[2])
            except ValueError:
                continue
            typed = self._typed(source)
            if typed is None:
                continue
            row, binding, value_vector = typed
            if row.get("kind") != "association" or row.get("bsc_version") != ASSOCIATION_VERSION:
                continue
            key = holographic.bind(association_atom("subject", subject), association_atom("relation", relation))
            recovered = holographic.bind(binding, key)
            if (recovered != value_vector
                    or value_vector != association_atom("value", value)):
                continue
            results.append(dict(source, subject=subject, relation=relation, value=value,
                                bsc_association_version=ASSOCIATION_VERSION,
                                bsc_value_similarity=holographic.similarity(recovered, value_vector),
                                source_content_sha256=row["source_sha256"]))
        results = self._still_current(results)
        values = {r["value"] for r in results}
        return {"results": results[:limit], "observed_result_count": len(results),
                "version": ASSOCIATION_VERSION, "candidate_limit": self._candidate_limit,
                "omitted_result_count": max(0, len(results)-limit),
                "observed_value_count": len(values),
                "value_ambiguity": "observed_multiple" if len(values)>1 else "not_observed",
                "retrieval_status": "supported" if results else "insufficient_evidence",
                "abstention_reason": None if results else "no_eligible_literal_association",
                "exhaustive": False, "learned_semantics": False,
                "evidence_policy": "explicit-literal-roles-not-entailment"}

    def recall_sequence(self, episode, limit=32, *, prefetch=False, from_position=0):
        episode = _field(episode)
        if type(limit) is not int or not 1 <= limit <= 32 or type(prefetch) is not bool or type(from_position) is not int or not 0 <= from_position <= 255:
            raise ValueError("invalid sequence recall options")
        results = []
        for source in self._candidates(episode + " step", prefetch=prefetch):
            parsed = parse_sequence(source["content"])
            if parsed is None or parsed[0] != episode or parsed[1] < from_position:
                continue
            typed = self._typed(source)
            if typed is None:
                continue
            row, binding, value_vector = typed
            if row.get("kind") != "sequence" or row.get("bsc_version") != SEQUENCE_VERSION:
                continue
            expected_binding, expected_value = encode_sequence(*parsed)
            if binding != expected_binding or value_vector != expected_value:
                continue
            results.append(dict(source, episode=episode, position=parsed[1], value=parsed[2],
                                bsc_sequence_version=SEQUENCE_VERSION,
                                bsc_value_similarity=holographic.similarity(value_vector, expected_value),
                                source_content_sha256=row["source_sha256"]))
        results = self._still_current(results)
        results.sort(key=lambda r: (r["position"], r["id"]))
        by_position = {}
        for row in results:
            by_position.setdefault(row["position"], set()).add(row["value"])
        positions = sorted(by_position)
        return {"results": results[:limit], "observed_result_count": len(results),
                "version": SEQUENCE_VERSION, "candidate_limit": self._candidate_limit,
                "omitted_result_count": max(0, len(results)-limit),
                "observed_positions": positions,
                "missing_interior_positions": [p for p in range(positions[0], positions[-1]) if p not in by_position] if positions else [],
                "ambiguous_positions": sorted(p for p, values in by_position.items() if len(values)>1),
                "retrieval_status": "supported" if results else "insufficient_evidence",
                "abstention_reason": None if results else "no_eligible_literal_sequence",
                "exhaustive": False, "complete_sequence": False,
                "learned_semantics": False,
                "evidence_policy": "explicit-literal-positions-not-chronology"}
