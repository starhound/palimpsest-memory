"""Local parser identity for explicit ingestion only; no runtime downloads."""

import hashlib
import importlib.metadata
import importlib.util
import json
import platform
from pathlib import Path

POLICY = "parser-cache-v1"
EXTRACTOR_VERSION = "native-extraction-v1"
GRAMMARS = {"javascript", "typescript", "java", "go", "rust"}


def _package(name):
    module = name.replace("-", "_")
    spec = importlib.util.find_spec(module)
    if spec is None:
        return {"available": False}
    try:
        version = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        # A Python wrapper hash cannot identify its native grammar binary.
        # Explicit ingestion refuses rather than certifying an unknown version.
        raise ValueError("unidentifiable installed parser package") from None
    return {"available": True, "version": version}


def fingerprint(language, path):
    """Bind extraction to interpreter, local implementation and grammar packages.

    Callers cache this only within one explicit indexing request. Read/query
    paths never compute it and never implicitly refresh an existing index.
    """
    root = Path(__file__).parent
    identity = {
        "policy": POLICY,
        "extractor_version": EXTRACTOR_VERSION,
        "extractor_sha256": {
            Path(name).name: hashlib.sha256((root / name).read_bytes()).hexdigest()
            for name in (
                "domains/repositories/code_index.py",
                "domains/operations/parsers.py",
                "parser_identity.py",
                "parser_worker.py",
                "domains/operations/typescript_path_aliases.py",
            )
        },
        "python": {
            "implementation": platform.python_implementation(),
            "version": platform.python_version(),
        },
        "language": language,
        "variant": "tsx"
        if language == "typescript" and str(path).endswith(".tsx")
        else language,
        "packages": {},
    }
    if language in GRAMMARS:
        identity["packages"] = {
            name: _package(name) for name in ("tree-sitter", "tree-sitter-" + language)
        }
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def read_snapshot(current):
    """Legacy/unknown fingerprints cannot authorize reuse; retain old provenance."""
    if current is None:
        return {}, None
    if current["backend"] == "native":
        try:
            manifest = json.loads(current["snapshot"])
        except (ValueError, TypeError):
            manifest = None
        if (
            isinstance(manifest, dict)
            and manifest.get("version") == POLICY
            and isinstance(manifest.get("fingerprints"), dict)
            and all(
                isinstance(k, str)
                and isinstance(v, str)
                and len(v) == 64
                and all(c in "0123456789abcdef" for c in v)
                for k, v in manifest["fingerprints"].items()
            )
        ):
            return manifest["fingerprints"], manifest.get("previous_backend")
    return {}, dict(current)


def read_file_outcomes(current):
    """Return hash-bound per-file parser outcomes from a trusted native snapshot."""
    if current is None or current.get('backend') != 'native':
        return {}
    try:
        manifest = json.loads(current['snapshot'])
    except (ValueError, TypeError, KeyError, RecursionError):
        return {}
    outcomes = (manifest.get('parse_outcomes')
                if isinstance(manifest, dict) and manifest.get('version') == POLICY else None)
    if not isinstance(outcomes, dict):
        return {}
    allowed = {'declarations', 'no_declarations', 'unsupported_grammar',
               'syntax_error', 'parser_unavailable'}
    result = {}
    for path, item in outcomes.items():
        if (isinstance(path, str) and isinstance(item, dict)
                and item.get('outcome') in allowed
                and isinstance(item.get('content_hash'), str)
                and len(item['content_hash']) == 64
                and all(char in '0123456789abcdef' for char in item['content_hash'])
                and isinstance(item.get('parser_fingerprint'), str)
                and len(item['parser_fingerprint']) == 64
                and all(char in '0123456789abcdef' for char in item['parser_fingerprint'])):
            result[path] = item
    return result
