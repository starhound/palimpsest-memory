"""Literal episode positions, not inferred chronology or learned sequence recall."""

import hashlib
import json
import re

from . import holographic
from .bsc_association import MAX_CANDIDATES, _field

VERSION = "native-bsc-sequence-v1"


def parse(content):
    parts = content.split(" | ")
    if len(parts) != 3:
        return None
    try:
        episode, step, value = [_field(part) for part in parts]
    except ValueError:
        return None
    if not re.fullmatch(r"step:(0|[1-9][0-9]{0,2})", step):
        return None
    position = int(step[5:])
    if position > 255:
        return None
    return episode, position, value


def _atom(role, value):
    return holographic.atomic(
        json.dumps([VERSION, role, value], ensure_ascii=False, separators=(",", ":"))
    )


def encode(episode, position, value):
    value_vector = _atom("value", value)
    binding = holographic.bind(
        _atom("episode", episode), holographic.permute(value_vector, position)
    )
    return binding, value_vector


def recall(store, episode, limit=32, prefetch=False, principal=None, from_position=0):
    episode = _field(episode)
    if type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError("sequence limit must be between 1 and 32")
    if type(prefetch) is not bool:
        raise ValueError("prefetch must be boolean")
    if type(from_position) is not int or not 0 <= from_position <= 255:
        raise ValueError("from_position must be an integer between 0 and 255")
    with store.read_session():

        def search():
            return store.search(
                episode + " step",
                limit=MAX_CANDIDATES,
                resolve=False,
                prefetch=prefetch,
                principal=principal,
            )

        candidates = search()
        from .bsc_sequence_projection import lookup

        # Literal selection cannot admit a source; it only narrows the
        # already-authorized bounded window before decoding derived payloads.
        selected = []
        for row in candidates:
            parsed = parse(row["content"])
            if (
                parsed is not None
                and parsed[0] == episode
                and parsed[1] >= from_position
            ):
                selected.append((row, parsed))
        projections = lookup(store, [row for row, _ in selected]) if selected else {}
        results = []
        episode_key = None
        value_vectors = {}
        for row, (_, position, value) in selected:
            # Reuse deterministic atoms only within this authorized request.
            # Every source keeps its own position binding and citation.
            if episode_key is None:
                episode_key = _atom("episode", episode)
            if row["id"] in projections:
                binding, value_vector = projections[row["id"]]
            else:
                if value not in value_vectors:
                    value_vectors[value] = _atom("value", value)
                value_vector = value_vectors[value]
                binding = holographic.bind(
                    episode_key, holographic.permute(value_vector, position)
                )
            recovered = holographic.unpermute(
                holographic.bind(binding, episode_key), position
            )
            # A checksummed pair may belong to another episode or position.
            # Never let inconsistent derived data change source recall metadata.
            if recovered != value_vector:
                if value not in value_vectors:
                    value_vectors[value] = _atom("value", value)
                value_vector = value_vectors[value]
                binding = holographic.bind(
                    episode_key, holographic.permute(value_vector, position)
                )
                recovered = holographic.unpermute(
                    holographic.bind(binding, episode_key), position
                )
            results.append(
                dict(
                    row,
                    episode=episode,
                    position=position,
                    value=value,
                    bsc_sequence_version=VERSION,
                    bsc_value_similarity=holographic.similarity(
                        recovered, value_vector
                    ),
                    source_content_sha256=hashlib.sha256(
                        row["content"].encode()
                    ).hexdigest(),
                )
            )
        # A lifecycle callback can end our snapshot: re-admit current sources.
        if results:
            current = {row["id"]: row for row in search()}
            metadata = (
                "episode",
                "position",
                "value",
                "bsc_sequence_version",
                "bsc_value_similarity",
                "source_content_sha256",
            )
            results = [
                dict(current[row["id"]], **{k: row[k] for k in metadata})
                for row in results
                if row["id"] in current
                and current[row["id"]]["content"] == row["content"]
            ]
        results.sort(key=lambda row: (row["position"], row["id"]))
        # Repeated evidence for one literal action is not a competing value.
        # Count only fully re-admitted values, before display truncation.
        values_by_position = {}
        for row in results:
            values_by_position.setdefault(row["position"], set()).add(row["value"])
        observed_positions = sorted(values_by_position)
        # Only the interior of the admitted window is observable. Never infer
        # an origin, an ending, or completeness from a bounded candidate set.
        missing_interior_positions = (
            [
                position
                for position in range(observed_positions[0], observed_positions[-1])
                if position not in values_by_position
            ]
            if observed_positions
            else []
        )
        return {
            "observed_positions": observed_positions,
            "missing_interior_positions": missing_interior_positions,
            "observed_result_count": len(results),
            "omitted_result_count": max(0, len(results) - limit),
            "results": results[:limit],
            "version": VERSION,
            "retrieval_status": "supported" if results else "insufficient_evidence",
            "abstention_reason": None if results else "no_eligible_literal_sequence",
            "exhaustive": False,
            "candidate_limit": MAX_CANDIDATES,
            "learned_semantics": False,
            "complete_sequence": False,
            "ambiguous_positions": sorted(
                p for p, values in values_by_position.items() if len(values) > 1
            ),
            "evidence_policy": "explicit-literal-positions-not-chronology",
        }
