"""Offline, synthetic-only corpus snapshots; no Store, provider, or replay access."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from . import ingestion

SCHEMA_VERSION = "1.0.0"
RUNNER_VERSION = "1.0.0"
SAFETY_POLICY_VERSION = "synthetic-only-v1"
MAX_CORPUS_BYTES = 1024 * 1024
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
SECRET = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16}|"
    r"\bBearer\s+\S+|-----BEGIN[^\n]*PRIVATE KEY-----", re.I
)
EXCLUSION_REASONS = frozenset({"out-of-scope", "duplicate", "held-out", "withdrawn"})


def canonical_bytes(value):
    """UTF-8, sorted object keys, compact JSON, no floats or Unicode rewriting."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256(value):
    return hashlib.sha256(value).hexdigest()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


def _safe_text(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 16000
            or any(ord(c) < 32 and c not in "\n\t" for c in value)
            or any(0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ValueError("invalid text")
    if SECRET.search(value) or ingestion.redact_secrets(value)[1]:
        raise ValueError("secret-like input rejected; redact before use")
    return value


def _token(value):
    _safe_text(value)
    if not TOKEN.fullmatch(value):
        raise ValueError("invalid metadata token")
    return value


def _fields(value, expected):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError("invalid object fields")


def _versions(value):
    if not isinstance(value, dict) or not value:
        raise ValueError("explicit version mapping required")
    return {_token(k): _token(v) for k, v in value.items()}


def load_corpus(path):
    """Read only the explicit JSON file; no directory crawling or export inputs."""
    path = Path(os.path.abspath(path))
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("symlink corpus paths are not allowed")
    if path.suffix != ".json" or not path.is_file():
        raise ValueError("an explicit JSON fixture file is required")
    with path.open("rb") as stream:
        raw = stream.read(MAX_CORPUS_BYTES + 1)
    if len(raw) > MAX_CORPUS_BYTES:
        raise ValueError("corpus exceeds size limit")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=_reject_constant)
    except (UnicodeError, ValueError, RecursionError):
        # Never echo paths, raw JSON, field names, or decoder source excerpts.
        raise ValueError("invalid corpus JSON") from None


def normalize_corpus(corpus):
    """Validate every record, including excluded ones, before producing output."""
    if len(canonical_bytes(corpus)) > MAX_CORPUS_BYTES:
        raise ValueError("corpus exceeds size limit")
    _fields(corpus, {"schema_version", "corpus_version", "provenance",
                     "policy_versions", "model_versions", "records", "exclusions"})
    if corpus["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported corpus schema")
    if corpus["provenance"] != "synthetic":
        raise ValueError("only reviewed synthetic fixtures are supported; no conversation imports")
    records = corpus["records"]
    if not isinstance(records, list) or not records or len(records) > MAX_RECORDS:
        raise ValueError("nonempty records list required")
    validated = []
    seen = set()
    for record in records:
        _fields(record, {"id", "kind", "text"})
        ident = _token(record["id"])
        if ident in seen:
            raise ValueError("duplicate record id")
        seen.add(ident)
        if record["kind"] not in ("memory", "query"):
            raise ValueError("unsupported record kind")
        validated.append({"id": ident, "kind": record["kind"],
                          "text": _safe_text(record["text"])})
    if not isinstance(corpus["exclusions"], list) or len(corpus["exclusions"]) > MAX_RECORDS:
        raise ValueError("exclusions must be an explicit list")
    excluded = set()
    exclusions = []
    for item in corpus["exclusions"]:
        _fields(item, {"id", "reason"})
        ident = _token(item["id"])
        if ident not in seen or ident in excluded:
            raise ValueError("unknown or duplicate exclusion id")
        if item["reason"] not in EXCLUSION_REASONS:
            raise ValueError("invalid exclusion reason")
        excluded.add(ident)
        exclusions.append({"id": ident, "reason": item["reason"]})
    included = sorted((r for r in validated if r["id"] not in excluded), key=lambda r: r["id"])
    if not included:
        raise ValueError("effective corpus is empty")
    return {"schema_version": SCHEMA_VERSION, "corpus_version": _token(corpus["corpus_version"]),
            "provenance": "synthetic", "policy_versions": _versions(corpus["policy_versions"]),
            "model_versions": _versions(corpus["model_versions"]), "records": included,
            "exclusions": sorted(exclusions, key=lambda item: item["id"])}


def build_snapshot(corpus, *, commit, working_tree_dirty):
    """Pure deterministic snapshot API. Commit must be a full Git object ID."""
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("full lowercase Git commit required")
    if type(working_tree_dirty) is not bool:
        raise ValueError("explicit working tree state required")
    normalized = normalize_corpus(corpus)
    report = {"schema_version": SCHEMA_VERSION, "runner_version": RUNNER_VERSION,
              "commit": commit, "working_tree_dirty": working_tree_dirty,
              "safety_policy_version": SAFETY_POLICY_VERSION,
              "runner_sha256": sha256(Path(__file__).read_bytes()),
              "secret_detector_sha256": sha256(Path(ingestion.__file__).read_bytes()),
              "corpus_sha256": sha256(canonical_bytes(normalized)),
              "corpus": normalized,
              "counts": {"included": len(normalized["records"]),
                         "excluded": len(normalized["exclusions"])}}
    report["snapshot_sha256"] = sha256(canonical_bytes(report))
    return report


def snapshot_file(path):
    root = Path(__file__).resolve().parent.parent
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True,
            stderr=subprocess.DEVNULL).strip()
        dirty = bool(subprocess.check_output(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
            stderr=subprocess.DEVNULL))
    except (OSError, subprocess.CalledProcessError):
        raise ValueError("Git provenance unavailable") from None
    return build_snapshot(load_corpus(path), commit=commit, working_tree_dirty=dirty)


def write_snapshot(path, report):
    """Publish a complete private artifact atomically, without clobbering any target."""
    path = Path(os.path.abspath(path))
    if any(p.is_symlink() for p in path.parents):
        raise ValueError("symlink output directories are not allowed")
    content = canonical_bytes(report) + b"\n"
    fd, temporary = tempfile.mkstemp(prefix=".corpus-snapshot-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        os.unlink(temporary)


MAX_SNAPSHOT_BYTES = 2 * MAX_CORPUS_BYTES
MAX_RECORDS = 1000


def _hash_text(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def verify_snapshot(report):
    """Validate artifact integrity, not the authenticity of its producer."""
    try:
        _fields(report, {"schema_version", "runner_version", "commit", "working_tree_dirty",
                         "safety_policy_version", "runner_sha256", "secret_detector_sha256",
                         "corpus_sha256", "corpus", "counts", "snapshot_sha256"})
        if (report['schema_version'] != SCHEMA_VERSION
                or report['runner_version'] != RUNNER_VERSION
                or report['safety_policy_version'] != SAFETY_POLICY_VERSION
                or type(report['working_tree_dirty']) is not bool
                or not isinstance(report['commit'], str)
                or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', report['commit'])
                or any(not _hash_text(report[k]) for k in ('runner_sha256', 'secret_detector_sha256',
                                                         'corpus_sha256', 'snapshot_sha256'))):
            raise ValueError
        body = {k:v for k,v in report.items() if k != 'snapshot_sha256'}
        if report['snapshot_sha256'] != sha256(canonical_bytes(body)):
            raise ValueError
        corpus = report['corpus']
        _fields(corpus, {"schema_version", "corpus_version", "provenance",
                         "policy_versions", "model_versions", "records", "exclusions"})
        if corpus['schema_version'] != SCHEMA_VERSION or corpus['provenance'] != 'synthetic':
            raise ValueError
        _token(corpus['corpus_version'])
        _versions(corpus['policy_versions']); _versions(corpus['model_versions'])
        records, exclusions = corpus['records'], corpus['exclusions']
        if len(canonical_bytes(report)) > MAX_SNAPSHOT_BYTES:
            raise ValueError
        if (not isinstance(records, list) or not records or len(records) > MAX_RECORDS
                or not isinstance(exclusions, list) or len(exclusions) > MAX_RECORDS):
            raise ValueError
        ids = []
        for record in records:
            _fields(record, {'id', 'kind', 'text'})
            ids.append(_token(record['id']))
            if record['kind'] not in ('memory', 'query'):
                raise ValueError
            _safe_text(record['text'])
        excluded_ids = []
        for exclusion in exclusions:
            _fields(exclusion, {'id', 'reason'})
            excluded_ids.append(_token(exclusion['id']))
            if exclusion['reason'] not in EXCLUSION_REASONS:
                raise ValueError
        if (ids != sorted(set(ids)) or excluded_ids != sorted(set(excluded_ids))
                or set(ids).intersection(excluded_ids)):
            raise ValueError
        _fields(report['counts'], {'included', 'excluded'})
        if (any(type(v) is not int for v in report['counts'].values())
                or report['counts'] != {'included': len(records), 'excluded': len(exclusions)}
                or report['corpus_sha256'] != sha256(canonical_bytes(corpus))):
            raise ValueError
        return {'valid': True, 'policy': 'snapshot-integrity-v1', 'authenticated': False}
    except (TypeError, ValueError, KeyError, UnicodeError, RecursionError):
        raise ValueError('invalid snapshot') from None


def read_snapshot(path):
    """Bounded read-only JSON artifact loading; no symlink traversal."""
    try:
        path = Path(os.path.abspath(path))
        if (path.suffix != '.json' or not path.is_file()
                or any(p.is_symlink() for p in (path, *path.parents))):
            raise ValueError
        with path.open('rb') as stream:
            raw = stream.read(MAX_SNAPSHOT_BYTES + 1)
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise ValueError
        report = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs,
                            parse_constant=_reject_constant)
        verify_snapshot(report)
        return report
    except (OSError, TypeError, ValueError, UnicodeError, RecursionError):
        raise ValueError('invalid snapshot file') from None


def compare_snapshots(left, right, *, max_changes=100):
    """Content-free drift report over two integrity-verified offline artifacts."""
    if type(max_changes) is not int or not 1 <= max_changes <= MAX_RECORDS:
        raise ValueError('invalid snapshot comparison limit')
    verify_snapshot(left); verify_snapshot(right)
    a = {r['id']: r for r in left['corpus']['records']}
    b = {r['id']: r for r in right['corpus']['records']}
    differences = {'added': sorted(b.keys() - a.keys()),
                   'removed': sorted(a.keys() - b.keys()),
                   'changed': sorted(k for k in a.keys() & b.keys() if a[k] != b[k])}
    excluded_a = {r['id']: r['reason'] for r in left['corpus']['exclusions']}
    excluded_b = {r['id']: r['reason'] for r in right['corpus']['exclusions']}
    exclusion_counts = {'added': len(excluded_b.keys() - excluded_a.keys()),
                        'removed': len(excluded_a.keys() - excluded_b.keys()),
                        'changed': sum(excluded_a[k] != excluded_b[k]
                                       for k in excluded_a.keys() & excluded_b.keys())}
    remaining = max_changes
    ids = {}
    for name, values in differences.items():
        ids[name] = values[:remaining]
        remaining -= len(ids[name])
    provenance = ('commit', 'working_tree_dirty', 'runner_version', 'runner_sha256',
                  'secret_detector_sha256', 'safety_policy_version')
    return {'valid': True, 'authenticated': False,
            'same_snapshot': left['snapshot_sha256'] == right['snapshot_sha256'],
            'same_corpus': left['corpus_sha256'] == right['corpus_sha256'],
            'same_effective_records': a == b,
            'exclusions_changed': excluded_a != excluded_b,
            'exclusion_counts': exclusion_counts,
            'record_counts': {k:len(v) for k,v in differences.items()},
            'record_ids': ids,
            'record_ids_truncated': sum(map(len, differences.values())) > max_changes,
            'provenance_changes': [key for key in provenance if left[key] != right[key]],
            'version_changes': [key for key in ('corpus_version', 'policy_versions', 'model_versions')
                                if left['corpus'][key] != right['corpus'][key]]}


def main(argv=None):
    """Read-only verify CLI; never emits corpus text or input paths."""
    import argparse
    class SafeParser(argparse.ArgumentParser):
        def error(self, message):
            raise ValueError('invalid snapshot arguments')
    try:
        parser = SafeParser(description='Verify offline synthetic snapshot integrity (not authenticity)')
        parser.add_argument('operation', choices=['verify', 'compare'])
        parser.add_argument('snapshot')
        parser.add_argument('other', nargs='?')
        parser.add_argument('--max-changes', type=int, default=100)
        args = parser.parse_args(argv)
        if args.operation == 'verify':
            if args.other is not None:
                raise ValueError
            result = verify_snapshot(read_snapshot(args.snapshot))
            status = 0
        else:
            if args.other is None:
                raise ValueError
            result = compare_snapshots(read_snapshot(args.snapshot), read_snapshot(args.other),
                                       max_changes=args.max_changes)
            status = 0 if result['same_snapshot'] else 1
    except (OSError, TypeError, ValueError, UnicodeError, RecursionError):
        result = {'valid': False, 'reason': 'invalid_or_unavailable_snapshot'}
        status = 2
    print(json.dumps(result, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
