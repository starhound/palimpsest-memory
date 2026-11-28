"""Explicit known-key derived-vector projection/copy between ready backends.

This is an operator tool for copying already-derived vectors for explicitly
known keys from one ready backend to another. It is not a Store backfill, not a
migration, and it makes no retention or deletion proof. Selecting backends or
inspecting records never copies anything.

The default mode is a read-only dry run: it classifies explicitly listed
``[key, complete expected identity]`` records against both stores and performs
no writes and no initialization. Copying requires the separate explicit
``apply`` authorization, and overwriting an occupied mismatched destination
record additionally requires explicit ``replace`` authorization. The tool
never creates or initializes an index: a destination that is not already ready
is refused before any write, and this module never calls any backend's
``initialize()``.

There is no schema journal. After any stop the operator restarts by re-running
the projection; already-identical destination records are skipped by readback,
never by trusting a journal. Every write is verified by reading the exact
stored vector and identity back, and the source is re-read after each write to
detect in-flight changes to content, scope, or revision. The authoritative
source is never mutated by this tool.

A total cooperative deadline and the record-count bound are admitted before
any I/O. The deadline is checked between operations and never pretends to
force-interrupt a request in flight. All outputs are sanitized aggregates:
record keys, endpoints, credentials, and content never appear in them.
"""
from __future__ import annotations

import math
import time

from .vector_identity import GENERATION_POLICY, compatible, unit_vector

MAX_RECORDS = 1000
MAX_KEY_LENGTH = 512
MAX_STRING_FIELD = 4096
MAX_DIMENSION = 65536
COMPONENT_TOLERANCE = 5e-9
IDENTITY_FIELDS = frozenset((
    "model_id", "dimension", "normalized", "content_sha256", "namespace",
    "workspace", "source_revision", "generation_policy"))
COUNT_FIELDS = ("copy_required", "copied", "replaced", "skipped_identical",
                "conflict", "source_missing", "source_mismatch", "source_changed",
                "unavailable", "failed", "not_attempted")


def _admit_deadline(deadline):
    """Admission-time deadline validation; raised before any store I/O."""
    if deadline is None:
        return None
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        raise ValueError("deadline must be a number of seconds")
    if not math.isfinite(float(deadline)) or not 0 < deadline <= 300:
        raise ValueError("deadline must be finite and positive")
    return float(deadline)


def _admit_records(records):
    """Validate the finite explicit record list before any store I/O."""
    if not isinstance(records, (list, tuple)):
        raise ValueError("records must be a finite sequence")
    if len(records) > MAX_RECORDS:
        raise ValueError("records must be at most %d" % MAX_RECORDS)
    seen = set()
    admitted = []
    for record in records:
        if not isinstance(record, (list, tuple)) or len(record) != 2:
            raise ValueError("invalid projection record")
        key, expected = record
        if (not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH
                or any(ord(character) < 32 or ord(character) == 127 or 0xD800 <= ord(character) <= 0xDFFF
                       for character in key)):
            raise ValueError("invalid projection record key")
        if key in seen:
            raise ValueError("duplicate projection record key")
        seen.add(key)
        if not isinstance(expected, dict) or set(expected) != IDENTITY_FIELDS:
            raise ValueError("complete expected identity required")
        if (expected["generation_policy"] != GENERATION_POLICY
                or expected["normalized"] is not True
                or type(expected["dimension"]) is not int
                or not 1 <= expected["dimension"] <= MAX_DIMENSION
                or not isinstance(expected["source_revision"], str)
                or len(expected["source_revision"]) > MAX_STRING_FIELD
                or any(not isinstance(expected[field], str) or not expected[field]
                       or len(expected[field]) > MAX_STRING_FIELD
                       for field in ("model_id", "namespace", "workspace",
                                     "content_sha256"))
                or len(expected["content_sha256"]) != 64
                or any(character not in "0123456789abcdef"
                       for character in expected["content_sha256"])):
            raise ValueError("invalid expected identity")
        admitted.append((key, dict(expected)))
    return admitted


def _components(vector):
    """Numeric-only vector components; booleans and strings are refused."""
    if isinstance(vector, (str, bytes)) or not isinstance(vector, (list, tuple)):
        raise ValueError("vector components must be numeric")
    values = []
    for component in vector:
        if isinstance(component, bool) or not isinstance(component, (int, float)):
            raise ValueError("vector components must be numeric")
        values.append(component)
    if not values:
        raise ValueError("invalid vector shape or values")
    return values


def _matching_record(record, expected):
    """Return the numeric source record when it matches the expected identity."""
    try:
        vector, metadata = record
        values = _components(vector)
        if not isinstance(metadata, dict) or not compatible((values, metadata), expected):
            return None
        return values, metadata
    except (TypeError, ValueError, OverflowError):
        return None


def _records_identical(destination_record, source_record):
    """Same stored vector (within storage precision) and identical identity."""
    try:
        destination_vector, destination_metadata = destination_record
        source_vector, source_metadata = source_record
        if not compatible(destination_record, source_metadata):
            return False
        left = unit_vector(_components(destination_vector))
        right = unit_vector(source_vector)
        return (len(left) == len(right)
                and all(abs(a - b) <= COMPONENT_TOLERANCE
                        for a, b in zip(left, right))
                and destination_metadata == source_metadata)
    except (TypeError, ValueError, OverflowError):
        return False


def _ready(store):
    try:
        return store.inspect().get("ready") is True
    except Exception:
        return False


def project_records(source, destination, records, *, apply=False, replace=False,
                    deadline=None, monotonic=time.monotonic):
    """Explicit cooperative copy; counters certify verified reads, never erasure."""
    from copy import deepcopy
    if type(apply) is not bool or type(replace) is not bool:
        raise ValueError('projection flags must be boolean')
    admitted = _admit_records(records)
    deadline = _admit_deadline(deadline)
    start = monotonic()
    manifest = {'apply': apply, 'replace': replace, 'ok': False,
                'source_ready': False, 'destination_ready': False,
                'counts': dict.fromkeys(COUNT_FIELDS, 0), 'writes': 0,
                'verified': 0, 'reasons': []}
    counts = manifest['counts']
    def expired():
        return deadline is not None and monotonic() - start >= deadline
    def reason(value):
        if value not in manifest['reasons']:
            manifest['reasons'].append(value)
    def call(action):
        if expired():
            raise TimeoutError
        value = action()
        if expired():
            raise TimeoutError
        return value
    try:
        manifest['source_ready'] = call(lambda: _ready(source))
        manifest['destination_ready'] = call(lambda: _ready(destination))
    except TimeoutError:
        reason('deadline_exceeded')
    if not manifest['source_ready']:
        reason('source_not_ready')
    if not manifest['destination_ready']:
        reason('destination_not_ready')
    if not admitted:
        reason('no_records')
    if not manifest['source_ready'] or not manifest['destination_ready']:
        counts['unavailable'] = len(admitted)
    else:
        halted = False
        for key, expected in admitted:
            if halted:
                counts['not_attempted'] += 1
                continue
            try:
                record = call(lambda: source.get(key))
                if record is None:
                    counts['source_missing'] += 1
                    continue
                match = _matching_record(record, expected)
                if match is None:
                    counts['source_mismatch'] += 1
                    continue
                match = deepcopy(match)
                existing = call(lambda: destination.get(key))
                if existing is not None and _records_identical(existing, match):
                    counts['skipped_identical'] += 1
                    continue
                if existing is not None and not replace:
                    counts['conflict'] += 1
                    continue
                if not apply:
                    counts['copy_required'] += 1
                    continue
                current = call(lambda: source.get(key))
                if not _records_identical(current, match):
                    counts['source_changed'] += 1
                    halted = True
                    continue
            except TimeoutError:
                reason('deadline_exceeded')
                counts['not_attempted'] += 1
                halted = True
                continue
            except Exception:
                counts['unavailable'] += 1
                continue
            # Once a mutation is attempted, every error stops this batch. The
            # next explicit invocation reconciles actual destination readback.
            try:
                if expired():
                    raise TimeoutError
                manifest['writes'] += 1
                destination.upsert(key, list(match[0]), deepcopy(match[1]))
            except Exception as exc:
                reason('deadline_exceeded' if isinstance(exc, TimeoutError) else 'write_failure')
                counts['failed'] += 1
                halted = True
                continue
            try:
                observed = call(lambda: destination.get(key))
                if not _records_identical(observed, match):
                    reason('write_verification_failed')
                    counts['failed'] += 1
                    halted = True
                    continue
                current = call(lambda: source.get(key))
                if not _records_identical(current, match):
                    counts['source_changed'] += 1
                    halted = True
                    continue
            except Exception as exc:
                reason('deadline_exceeded' if isinstance(exc, TimeoutError) else 'verification_unavailable')
                counts['failed'] += 1
                halted = True
                continue
            counts['copied' if existing is None else 'replaced'] += 1
            manifest['verified'] += 1
    for label in ('conflict', 'source_missing', 'source_mismatch', 'source_changed',
                  'unavailable', 'failed', 'not_attempted'):
        if counts[label]:
            reason(label)
    manifest['ok'] = not manifest['reasons']
    return manifest


def main(argv=None):
    """Bounded fixed-factory operator CLI; no index creation or implicit retry."""
    import argparse
    import json
    import os
    from .native_search_backends import native_vector_backend_from_environment
    class SafeParser(argparse.ArgumentParser):
        def error(self, message):
            raise ValueError('invalid projection arguments')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate projection field')
            result[key] = value
        return result
    def constant(value):
        raise ValueError('invalid projection number')
    stores = []
    try:
        parser = SafeParser(description='Explicit known-key derived-vector copy; default read-only')
        parser.add_argument('--records', required=True)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--replace', action='store_true')
        parser.add_argument('--deadline', type=float, default=30.)
        args = parser.parse_args(argv)
        with open(args.records, 'rb') as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('projection manifest too large')
        records = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant)
        _admit_records(records); _admit_deadline(args.deadline)
        source = native_vector_backend_from_environment()
        stores.append(source)
        prefix = 'PALIMPSEST_DESTINATION_VECTOR_'
        env = {'PALIMPSEST_NATIVE_VECTOR_' + key[len(prefix):]: value
               for key, value in os.environ.items() if key.startswith(prefix)}
        destination = native_vector_backend_from_environment(env)
        stores.append(destination)
        if source is None or destination is None:
            raise ValueError('explicit source and destination required')
        # Separate operator authorization opens only an existing SQLite table.
        # This never calls initialize() or performs index/schema creation.
        if args.apply and getattr(destination, 'backend', None) == 'sqlite3' and _ready(destination):
            destination.open_existing_writer()
        result = project_records(source, destination, records, apply=args.apply,
                                 replace=args.replace, deadline=args.deadline)
        status = 0 if result['ok'] else 1
    except Exception:
        result = {'ok': False, 'reasons': ['invalid_or_unavailable_projection']}
        status = 2
    finally:
        for store in stores:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    result = {'ok': False, 'reasons': ['cleanup_failed']}
                    status = 2
    print(json.dumps(result, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
