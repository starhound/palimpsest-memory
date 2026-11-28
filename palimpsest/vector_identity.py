"""Versioned enrichment identity; legacy records are never implicitly upgraded."""

from __future__ import annotations

import hashlib
import math
from itertools import islice

MAX_DIMENSION = 65536
MAX_BATCH = 1000

GENERATION_POLICY = "palimpsest-content-l2-v1"


def unit_vector(vector, dimension=None):
    """Validate before normalization, including overflow of otherwise finite inputs."""
    try:
        if isinstance(vector, (str, bytes, bytearray, dict)):
            raise ValueError
        if dimension is not None and (
            type(dimension) is not int or not 1 <= dimension <= MAX_DIMENSION
        ):
            raise ValueError
        raw = tuple(islice(iter(vector), MAX_DIMENSION + 1))
        if len(raw) > MAX_DIMENSION:
            raise ValueError
        if any(type(value) not in (int, float) for value in raw):
            raise ValueError
        values = tuple(float(value) for value in raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("invalid vector shape or values") from None
    if (
        not values
        or not all(math.isfinite(value) for value in values)
        or (
            dimension is not None
            and (
                type(dimension) is not int or dimension < 1 or len(values) != dimension
            )
        )
    ):
        raise ValueError("invalid vector shape or values")
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("invalid vector norm")
    return tuple(value / norm for value in values)


def identity(row, model, dimension):
    if not isinstance(model, str) or not model.strip():
        raise ValueError("embedding model is required")
    if type(dimension) is not int or dimension < 1:
        raise ValueError("embedding dimension must be positive")
    return {
        "model_id": model,
        "dimension": dimension,
        "normalized": True,
        "content_sha256": hashlib.sha256(row["content"].encode()).hexdigest(),
        "namespace": row["namespace"],
        "workspace": row["workspace"],
        "source_revision": row["vector_revision"]
        if "vector_revision" in row.keys()
        else "",
        "generation_policy": GENERATION_POLICY,
    }


def validate_record(vector, metadata):
    """Validate claimed dimensions even on unversioned backend writes."""
    if not isinstance(metadata, dict):
        raise ValueError("vector metadata must be an object")
    values = unit_vector(vector, metadata.get("dimension"))
    if "generation_policy" in metadata:
        if (
            metadata["generation_policy"] != GENERATION_POLICY
            or metadata.get("normalized") is not True
            or not isinstance(metadata.get("source_revision"), str)
            or len(metadata["source_revision"]) > 4096
            or not isinstance(metadata.get("model_id"), str)
            or not metadata["model_id"].strip()
            or type(metadata.get("dimension")) is not int
            or any(
                not isinstance(metadata.get(k), str) or not metadata[k]
                for k in ("namespace", "workspace", "content_sha256")
            )
            or len(metadata["content_sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in metadata["content_sha256"])
        ):
            raise ValueError("incomplete vector identity")
    return values


def compatible(record, expected):
    try:
        vector, metadata = record
        required = {
            "model_id",
            "dimension",
            "normalized",
            "content_sha256",
            "namespace",
            "workspace",
            "source_revision",
            "generation_policy",
        }
        if not isinstance(expected, dict) or not required.issubset(expected):
            return False
        validate_record(vector, expected)
        if not isinstance(metadata, dict) or any(
            metadata.get(k) != v for k, v in expected.items()
        ):
            return False
        validate_record(vector, metadata)
        return math.isclose(math.hypot(*vector), 1.0, rel_tol=1e-6, abs_tol=1e-6)
    except (TypeError, ValueError, OverflowError):
        return False


def batch_vectors(batch, count, model=None, dimension=None):
    """Validate the whole batch before any persistence or cache mutation."""
    if type(count) is not int or not 0 <= count <= MAX_BATCH:
        raise ValueError("invalid embedding batch count")
    if (
        not isinstance(batch.model_id, str)
        or not batch.model_id.strip()
        or (model and batch.model_id != model)
        or (dimension is not None and batch.dimension != dimension)
        or type(batch.dimension) is not int
        or batch.dimension < 1
        or getattr(batch, "normalized", True) is not True
    ):
        raise ValueError("embedding batch identity mismatch")
    vectors = list(islice(iter(batch.vectors), count + 1))
    if len(vectors) != count:
        raise ValueError("embedding batch size mismatch")
    return [unit_vector(vector, batch.dimension) for vector in vectors]
