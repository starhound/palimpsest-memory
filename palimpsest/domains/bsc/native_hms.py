"""Native holographic-memory scoring over already-admitted evidence.

BSC is a deterministic core representation, not a learned semantic provider.
This module never discovers candidates, stores facts, or grants authority.
Only explicit rebuild persists derived vectors in authoritative SQLite; reads never write.
"""

from . import holographic

VERSION = "native-hms-v1"
MAX_CANDIDATES = 200
MAX_TEXT_CHARACTERS = 4096
MAX_TOTAL_CHARACTERS = 32768


def score_candidates(query, candidates, *, store=None):
    """Return truthful per-row metadata, preserving input order/identity.

    Bound work before encoding, without prefix truncation or selective scoring.
    A failed/budgeted batch keeps the authoritative lexical ranking intact.
    """
    status = "scored"
    texts = [query] + [row["content"] for row in candidates]
    if (
        len(candidates) > MAX_CANDIDATES
        or any(len(text) > MAX_TEXT_CHARACTERS for text in texts)
        or sum(map(len, texts)) > MAX_TOTAL_CHARACTERS
    ):
        status = "budget-exceeded"
    scores = []
    if status == "scored":
        try:
            from .bsc_projection import lookup
            saved = lookup(store, candidates) if store is not None else {}
            vectors = {
                text: saved[text] if text in saved else holographic.encode_text(text)
                for text in dict.fromkeys(texts)
            }
            q = vectors[query]
            scores = [
                holographic.similarity(q, vectors[row["content"]]) for row in candidates
            ]
        except Exception:
            status = "unavailable"
    result = []
    for index, row in enumerate(candidates):
        value = dict(row, native_hms_version=VERSION, native_hms_status=status)
        if status == "scored":
            value.update(
                bsc_similarity=round(scores[index], 8),
                bsc_dimensions=holographic.DEFAULT_DIMENSIONS,
            )
        result.append(value)
    return result


def describe(store=None):
    from .bsc_projection import enabled
    # Static executable policy, not a claim a particular request was scored.
    return {
        "version": VERSION,
        "representation": "binary-spatter-code",
        "dimensions": holographic.DEFAULT_DIMENSIONS,
        "authority": "eligible-sqlite-evidence",
        "default_hybrid": "lexical+bsc+entity",
        "optional_vectors": "positive-vector-order+bsc-tiebreak",
        "vector_failure": "lexical-order-with-native-score-metadata",
        "policy_requests": "explicit-policy-path-no-bsc-rerank",
        "learned_semantics": False,
        "persistent_vectors": enabled(store),
        "projection_mode": "explicit-selected-facts-no-read-writes",
        "max_candidates": MAX_CANDIDATES,
        "max_text_characters": MAX_TEXT_CHARACTERS,
        "max_total_characters": MAX_TOTAL_CHARACTERS,
    }
