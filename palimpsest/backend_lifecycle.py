"""Restart-scoped derived backend selection and bounded read-only inspection."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import math
import time
from .vector_store import SQLiteVectorStore
from .vector_identity import validate_record, unit_vector


class ExplicitSQLiteBackend:
    """Inert configuration; writes require explicit initialize, reads use mode=ro.

    The caller must ensure the absolute path is on local storage. No filesystem
    locality detection or deletion-proof claim is made by this wrapper.
    """
    backend = "sqlite3"

    def __init__(self, path, dimension):
        if not isinstance(path, str) or not path or not Path(path).is_absolute():
            raise ValueError("SQLite requires an absolute local PATH")
        if type(dimension) is not int or dimension < 1:
            raise ValueError("dimension must be a positive integer")
        self.path = path
        self.dimension = dimension
        self._writer = None

    def initialize(self):
        if self._writer is None:
            self._writer = SQLiteVectorStore(self.path)

    def open_existing_writer(self):
        """Open a pre-existing derived table without creating or migrating it."""
        if self._writer is None:
            self._writer = SQLiteVectorStore(self.path, existing_only=True)

    def inspect(self):
        result = {"ready": False, "reason": "store_unavailable",
                  "backend": "sqlite3", "dimension": self.dimension,
                  "authoritative": False, "retention_proof": False}
        try:
            reader = SQLiteVectorStore(self.path, read_only=True)
            reader.close()
            result.update(ready=True, reason="ready")
        except (OSError, ValueError, sqlite3.Error):
            pass
        return result

    def get(self, key):
        reader = SQLiteVectorStore(self.path, read_only=True)
        try:
            record = reader.get(key)
            if record is None:
                return None
            vector, metadata = record
            values = validate_record(vector, metadata)
            if len(values) != self.dimension:
                raise ValueError('vector dimension mismatch')
            if 'generation_policy' in metadata and not math.isclose(math.hypot(*vector), 1., rel_tol=1e-6, abs_tol=1e-6):
                raise ValueError('nonunit stored vector')
            return list(vector), metadata
        finally:
            reader.close()

    def search(self, vector, limit=10):
        vector = unit_vector(vector, self.dimension)
        reader = SQLiteVectorStore(self.path, read_only=True)
        try:
            return reader.search(vector, limit)
        finally:
            reader.close()

    def upsert(self, key, vector, metadata=None):
        if self._writer is None:
            raise RuntimeError("explicit SQLite initialization required")
        values = validate_record(vector, {} if metadata is None else metadata)
        if len(values) != self.dimension:
            raise ValueError("vector dimension mismatch")
        self._writer.upsert(key, values, metadata)

    def delete(self, key):
        if self._writer is None:
            raise RuntimeError("explicit SQLite initialization required")
        self._writer.delete(key)

    def close(self):
        if self._writer is not None:
            self._writer.close()
            self._writer = None


MAX_CANDIDATES = 1000
_IDENTITY_FIELDS = {"model_id", "dimension", "normalized", "content_sha256",
                    "namespace", "workspace", "source_revision", "generation_policy"}


def parity_report(source, destination, candidates, *, timeout=None):
    """Inspect only caller-known keys, never enumerate, copy, or initialize.

    Ready means these candidates match caller identities on both ready stores,
    not that a migration occurred or that unlisted data is present or absent.
    Duplicate keys are ambiguous even when the expected identities agree.
    """
    from collections import Counter
    from .vector_identity import compatible, GENERATION_POLICY
    if not isinstance(candidates, (list, tuple)) or len(candidates) > MAX_CANDIDATES:
        raise ValueError("candidates must be a finite sequence of at most 1000")
    if timeout is not None and (type(timeout) not in (int, float)
            or not math.isfinite(timeout) or not 0 < timeout <= 300):
        raise ValueError("invalid parity timeout")
    for candidate in candidates:
        if not isinstance(candidate, (list, tuple)) or len(candidate) != 2:
            raise ValueError("invalid candidate")
        key, expected = candidate
        if (not isinstance(key, str) or not key or len(key) > 512
                or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in key)
                or not isinstance(expected, dict) or set(expected) != _IDENTITY_FIELDS):
            raise ValueError("complete expected identity required")
        if (expected["generation_policy"] != GENERATION_POLICY
                or expected["normalized"] is not True
                or type(expected["dimension"]) is not int or not 1 <= expected["dimension"] <= 65536
                or not isinstance(expected["source_revision"], str)
                or len(expected["source_revision"]) > 4096
                or any(not isinstance(expected[k], str) or not expected[k]
                       or len(expected[k]) > 4096
                       for k in ("model_id", "namespace", "workspace", "content_sha256"))
                or len(expected["content_sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in expected["content_sha256"])):
            raise ValueError("invalid expected identity")
    deadline = None if timeout is None else time.monotonic() + timeout
    def expired():
        return deadline is not None and time.monotonic() >= deadline
    def state(store):
        if expired():
            return {}
        try:
            value = store.inspect()
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}
    source_state, destination_state = state(source), state(destination)
    source_ready = source_state.get("ready") is True
    destination_ready = destination_state.get("ready") is True
    counts = dict.fromkeys(("compatible", "missing", "mismatch", "ambiguous", "unavailable"), 0)
    occurrences = Counter(key for key, _ in candidates)
    for key, expected in candidates:
        if occurrences[key] != 1:
            counts["ambiguous"] += 1
            continue
        if expired() or not source_ready or not destination_ready:
            counts["unavailable"] += 1
            continue
        if any("dimension" in value and (type(value["dimension"]) is not int
                    or value["dimension"] != expected["dimension"])
               for value in (source_state, destination_state)):
            counts["mismatch"] += 1
            continue
        try:
            left = source.get(key)
            if expired():
                counts["unavailable"] += 1
                continue
            right = destination.get(key)
            if expired():
                counts["unavailable"] += 1
                continue
            if left is None or right is None:
                category = "missing"
            elif (compatible(left, expected) and compatible(right, expected)
                  and all(math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-8)
                          for a, b in zip(left[0], right[0]))):
                category = "compatible"
            else:
                category = "mismatch"
        except Exception:
            category = "unavailable"
        counts[category] += 1
    reasons = [name for name in counts if name != "compatible" and counts[name]]
    if not source_ready or not destination_ready:
        reasons.append("store_not_ready")
    if not candidates:
        reasons.append("no_candidates")
    if expired():
        reasons.append("deadline_exceeded")
    return {"ready": not reasons, "source_ready": source_ready,
            "destination_ready": destination_ready, "counts": counts,
            "reasons": reasons}


def main(argv=None):
    """JSON report CLI; fixed factory selection only, no provider imports."""
    import argparse
    import json
    import os
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", help="JSON list of [known key, complete expected identity]")
    parser.add_argument("--destination-prefix", default="PALIMPSEST_DESTINATION_VECTOR_")
    parser.add_argument("--timeout", type=float, help="Cooperative parity deadline in seconds (at most 300)")
    args = parser.parse_args(argv)
    from .native_search_backends import native_vector_backend_from_environment
    stores = []
    try:
        source = native_vector_backend_from_environment()
        stores.append(source)
        if args.candidates is None:
            try:
                state = source.inspect()
                result = {"ready": state.get("ready") is True,
                          "reason": "ready" if state.get("ready") is True else "store_not_ready"}
            except Exception:
                result = {"ready": False, "reason": "store_unavailable"}
        else:
            with open(args.candidates, "rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("candidate file too large")
            candidates = json.loads(raw)
            env = {"PALIMPSEST_NATIVE_VECTOR_" + key[len(args.destination_prefix):]: value
                   for key, value in os.environ.items() if key.startswith(args.destination_prefix)}
            destination = native_vector_backend_from_environment(env)
            stores.append(destination)
            result = parity_report(source, destination, candidates, timeout=args.timeout)
    except Exception:
        result = {"ready": False, "reason": "invalid_or_unavailable_configuration"}
    finally:
        for store in stores:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    result = {"ready": False, "reason": "cleanup_failed"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
