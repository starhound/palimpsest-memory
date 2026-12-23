"""Explicit literal association lookup over authorized source facts, not extraction."""

import hashlib
import json
import unicodedata

from . import holographic

VERSION = "native-bsc-association-v1"
MAX_FIELD = 256
MAX_CANDIDATES = 64


def _field(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= MAX_FIELD
        or value != value.strip()
        or "|" in value
        or any(unicodedata.category(c).startswith("C") for c in value)
        or not any(c.isalnum() for c in value)
    ):
        raise ValueError(
            "association fields require 1..256 literal characters without pipes or controls"
        )
    return value


def _atom(role, value):
    return holographic.atomic(
        json.dumps([VERSION, role, value], ensure_ascii=False, separators=(",", ":"))
    )


def recall(store, subject, relation, limit=5, prefetch=False, principal=None):
    subject, relation = _field(subject), _field(relation)
    if type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError("association limit must be between 1 and 32")
    if type(prefetch) is not bool:
        raise ValueError("prefetch must be boolean")
    # Pin direct Store callers too. Service already owns a nested read session.
    with store.read_session():
        from functools import partial

        from palimpsest.retrieval import query_candidate_tokens

        # Structured role values are literal data. Only the no-signal lexical
        # case needs raw function-word tokens; ordinary searches stay unchanged.
        search = (
            store.search
            if query_candidate_tokens(subject + " " + relation)
            else partial(store._search, _literal_query=True)
        )
        candidates = search(
            subject + " " + relation,
            limit=MAX_CANDIDATES,
            resolve=False,
            prefetch=prefetch,
            principal=principal,
        )
        from .bsc_association_projection import lookup

        # Narrow only the already-authorized bounded source window. A derived
        # projection cannot make malformed or nonmatching literal roles eligible.
        selected = []
        for row in candidates:
            parts = row["content"].split(" | ")
            if len(parts) != 3 or parts[:2] != [subject, relation]:
                continue
            try:
                for part in parts:
                    _field(part)
            except ValueError:
                continue
            selected.append((row, parts[2]))
        projections = lookup(store, [row for row, _ in selected]) if selected else {}
        results = []
        key = None
        # Repeated sources remain separate evidence rows. Only deterministic
        # fallback value atoms are shared, within this authorized request.
        value_vectors = {}
        for row, value in selected:
            if key is None:
                key = holographic.bind(
                    _atom("subject", subject), _atom("relation", relation)
                )
            if row["id"] in projections:
                binding, value_vector = projections[row["id"]]
            else:
                if value not in value_vectors:
                    value_vectors[value] = _atom("value", value)
                value_vector = value_vectors[value]
                binding = holographic.bind(key, value_vector)
            recovered = holographic.bind(binding, key)
            # A valid checksum does not establish this literal role binding.
            # Inconsistent derived pairs fall back without repairing the cache.
            if recovered != value_vector:
                if value not in value_vectors:
                    value_vectors[value] = _atom("value", value)
                value_vector = value_vectors[value]
                binding = holographic.bind(key, value_vector)
                recovered = holographic.bind(binding, key)
            results.append(
                dict(
                    row,
                    subject=subject,
                    relation=relation,
                    value=value,
                    bsc_association_version=VERSION,
                    bsc_value_similarity=holographic.similarity(
                        recovered, value_vector
                    ),
                    source_content_sha256=hashlib.sha256(
                        row["content"].encode()
                    ).hexdigest(),
                )
            )
        # A nested lifecycle write can end the pinned read session. Re-admit
        # the exact source content after binding, including scope/expiry gates;
        # never let a derived vector certify an obsolete or changed source.
        if results:
            current = {
                row["id"]: row
                for row in search(
                    subject + " " + relation,
                    limit=MAX_CANDIDATES,
                    resolve=False,
                    prefetch=prefetch,
                    principal=principal,
                )
            }
            metadata = (
                "subject",
                "relation",
                "value",
                "bsc_association_version",
                "bsc_value_similarity",
                "source_content_sha256",
            )
            results = [
                dict(current[row["id"]], **{k: row[k] for k in metadata})
                for row in results
                if row["id"] in current
                and current[row["id"]]["content"] == row["content"]
            ]
        # Count only fully re-admitted, case-sensitive literal values. This is
        # a bounded observation, never evidence of uniqueness or completeness.
        value_count = len({row["value"] for row in results})
        return {
            "value_ambiguity": "observed_multiple"
            if value_count > 1
            else "not_observed",
            "observed_value_count": value_count,
            "observed_result_count": len(results),
            "omitted_result_count": max(0, len(results) - limit),
            "results": results[:limit],
            "version": VERSION,
            "retrieval_status": "supported" if results else "insufficient_evidence",
            "abstention_reason": None if results else "no_eligible_literal_association",
            "exhaustive": False,
            "candidate_limit": MAX_CANDIDATES,
            "learned_semantics": False,
            "evidence_policy": "explicit-literal-roles-not-entailment",
        }
