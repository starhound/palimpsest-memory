"""Build an evidence-bound release capability report from explicit receipts.

This tool reports evidence supplied by the caller; it does not probe production.
"""
import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MAX_EVIDENCE_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 32
_SOURCE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class EvidenceInputError(ValueError):
    """Evidence input is malformed or exceeds the documented limits."""


def _canonical_hash(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_source_sha(value):
    return isinstance(value, str) and _SOURCE_SHA_RE.fullmatch(value) is not None


def _valid_image_digest(value):
    return isinstance(value, str) and _IMAGE_DIGEST_RE.fullmatch(value) is not None


def _object_pairs_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceInputError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise EvidenceInputError(f"invalid JSON constant: {value}")


def _check_depth(value, depth=0):
    if isinstance(value, str):
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise EvidenceInputError("JSON strings must contain valid Unicode scalar values") from exc
    if depth > MAX_JSON_DEPTH:
        raise EvidenceInputError(f"JSON nesting exceeds {MAX_JSON_DEPTH} levels")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise EvidenceInputError("JSON object keys must be strings")
            _check_depth(key, depth + 1)
            _check_depth(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check_depth(child, depth + 1)


def _require_object(value, label, allowed=None):
    if not isinstance(value, dict):
        raise EvidenceInputError(f"{label} must be a JSON object")
    if allowed is not None:
        extra = set(value) - set(allowed)
        if extra:
            raise EvidenceInputError(f"{label} has unknown field(s): {', '.join(sorted(extra))}")
    return value


def _validate_provider_config(value, label):
    value = _require_object(value, label, {"providers"})
    if "providers" not in value:
        raise EvidenceInputError(f"{label}.providers is required")
    providers = _require_object(value["providers"], f"{label}.providers")
    for name, enabled in providers.items():
        if not isinstance(name, str) or not name:
            raise EvidenceInputError(f"{label}.providers names must be nonempty strings")
        if type(enabled) is not bool:
            raise EvidenceInputError(f"{label}.providers.{name} must be a boolean")
    return value


def _validate_receipt(receipt, label, activation=False):
    if receipt is None:
        return
    allowed = {"receipt_id", "source_commit", "image_digest"}
    if activation:
        allowed |= {"config", "observed"}
    else:
        allowed |= {"passed", "live", "capabilities"}
    receipt = _require_object(receipt, label, allowed)
    for field in ("receipt_id", "source_commit", "image_digest"):
        value = receipt.get(field)
        if value is not None and not isinstance(value, str):
            raise EvidenceInputError(f"{label}.{field} must be a string or null")
    if activation:
        if "observed" in receipt and type(receipt["observed"]) is not bool:
            raise EvidenceInputError(f"{label}.observed must be a boolean")
        if "config" in receipt:
            _validate_provider_config(receipt["config"], f"{label}.config")
    else:
        for field in ("passed", "live"):
            if field in receipt and type(receipt[field]) is not bool:
                raise EvidenceInputError(f"{label}.{field} must be a boolean")
        capabilities = receipt.get("capabilities", [])
        if not isinstance(capabilities, list) or not all(isinstance(item, str) and item for item in capabilities):
            raise EvidenceInputError(f"{label}.capabilities must be a list of nonempty strings")


def _validate_evidence(evidence):
    _check_depth(evidence)
    evidence = _require_object(evidence, "evidence", {
        "source", "code", "build_defaults", "production_config", "acceptance_receipt", "activation_receipt"
    })
    source = _require_object(evidence.get("source"), "source", {"commit", "image_digest"})
    for field in ("commit", "image_digest"):
        value = source.get(field)
        if value is not None and not isinstance(value, str):
            raise EvidenceInputError(f"source.{field} must be a string or null")

    code = _require_object(evidence.get("code"), "code")
    for name, declaration in code.items():
        if not isinstance(name, str) or not name:
            raise EvidenceInputError("code capability names must be nonempty strings")
        declaration = _require_object(declaration, f"code.{name}", {"paths"})
        if "paths" not in declaration:
            raise EvidenceInputError(f"code.{name}.paths is required")
        paths = declaration["paths"]
        if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
            raise EvidenceInputError(f"code.{name}.paths must be a list of nonempty strings")
        for path in paths:
            candidate = PurePosixPath(path)
            if candidate.is_absolute() or ".." in candidate.parts or "\\" in path:
                raise EvidenceInputError(f"code.{name}.paths must be repository-relative paths")

    _validate_provider_config(evidence.get("build_defaults"), "build_defaults")
    _validate_provider_config(evidence.get("production_config"), "production_config")
    _validate_receipt(evidence.get("acceptance_receipt"), "acceptance_receipt")
    _validate_receipt(evidence.get("activation_receipt"), "activation_receipt", activation=True)
    return evidence


def load_evidence(path):
    """Read bounded, strict UTF-8 JSON and validate its public shape."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    except OSError as exc:
        raise EvidenceInputError(f"cannot read evidence file: {exc}") from exc
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise EvidenceInputError(f"evidence exceeds {MAX_EVIDENCE_BYTES} bytes")
    try:
        decoded = raw.decode("utf-8", errors="strict")
        evidence = json.loads(decoded, object_pairs_hook=_object_pairs_no_duplicates,
                              parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise EvidenceInputError(f"invalid evidence JSON: {exc}") from exc
    return _validate_evidence(evidence)


def _receipt_matches(receipt, source, image):
    return (isinstance(receipt, dict)
            and isinstance(receipt.get("receipt_id"), str) and bool(receipt["receipt_id"].strip())
            and _valid_source_sha(source) and _valid_source_sha(receipt.get("source_commit"))
            and receipt.get("source_commit") == source
            and _valid_image_digest(image) and _valid_image_digest(receipt.get("image_digest"))
            and receipt.get("image_digest") == image)


def _commit_tree_paths(commit):
    output = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", "--name-only", commit], cwd=ROOT
    )
    return set(output.split(b"\0")[:-1])


def build_manifest(evidence):
    """Return a report whose positive claims require exact source/image receipts."""
    evidence = _validate_evidence(evidence)
    source = evidence["source"]
    commit, image = source.get("commit"), source.get("image_digest")
    checkout_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    source_matches_checkout = _valid_source_sha(commit) and commit == checkout_commit
    image_valid = _valid_image_digest(image)
    tree_paths = _commit_tree_paths(commit) if source_matches_checkout else set()
    code = evidence["code"]
    defaults = evidence["build_defaults"]["providers"]
    production = evidence["production_config"]
    prod_providers = production["providers"]
    acceptance = evidence.get("acceptance_receipt")
    activation = evidence.get("activation_receipt")
    acceptance_bound = _receipt_matches(acceptance, commit, image)
    acceptance_hash = _canonical_hash(acceptance) if isinstance(acceptance, dict) else None
    activation_bound = (_receipt_matches(activation, commit, image)
                        and activation.get("config") == production
                        and activation.get("observed") is True)
    activation_hash = _canonical_hash(activation) if isinstance(activation, dict) else None
    capabilities = {}
    for name, declaration in sorted(code.items()):
        paths = declaration.get("paths", [])
        present = bool(paths) and all(path.encode("utf-8") in tree_paths for path in paths)
        if not source_matches_checkout or not image_valid:
            code_claim = {"status": "unknown", "paths": paths}
        elif not present:
            code_claim = {"status": "unavailable", "paths": paths}
        else:
            code_claim = {"status": "available", "paths": paths}
        accepted = (acceptance_bound and acceptance.get("passed") is True
                    and acceptance.get("live") is True
                    and name in acceptance.get("capabilities", []))
        accept_claim = ({"status": "exercised", "receipt_id": acceptance["receipt_id"], "receipt_sha256": acceptance_hash}
                        if accepted else {"status": "unknown", "receipt_id": acceptance.get("receipt_id") if isinstance(acceptance, dict) else None})
        enabled = prod_providers.get(name)
        if enabled is False and activation_bound:
            activation_claim = {"status": "disabled", "receipt_id": activation["receipt_id"], "receipt_sha256": activation_hash}
        elif enabled is True and activation_bound:
            activation_claim = {"status": "active", "receipt_id": activation["receipt_id"], "receipt_sha256": activation_hash}
        else:
            activation_claim = {"status": "unknown", "receipt_id": activation.get("receipt_id") if isinstance(activation, dict) else None}
        capabilities[name] = {
            "code_availability": code_claim,
            "acceptance": accept_claim,
            "production_activation": activation_claim,
            "build_default": defaults.get(name, "unknown"),
            "production_config": enabled if isinstance(enabled, bool) else "unknown",
            "production_differs_from_build_default": name in defaults and isinstance(enabled, bool) and defaults[name] != enabled,
        }
    return {
        "version": "release-capability-v1",
        "source": {"commit": commit if _valid_source_sha(commit) else "unknown",
                   "image_digest": image if image_valid else "unknown"},
        "source_matches_checkout": source_matches_checkout,
        "production_config_sha256": _canonical_hash(production),
        "receipts": {
            "acceptance": {"receipt_id": acceptance.get("receipt_id"), "sha256": acceptance_hash} if isinstance(acceptance, dict) else None,
            "activation": {"receipt_id": activation.get("receipt_id"), "sha256": activation_hash} if isinstance(activation, dict) else None,
        },
        "capabilities": capabilities,
        "limits": ["This report summarizes supplied receipts and committed repository paths; it does not probe a running deployment.",
                   "Unknown means evidence is missing or does not bind to this exact source, image, and configuration."],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path, help="JSON evidence bundle")
    parser.add_argument("--output", required=True, type=Path, help="manifest output JSON")
    args = parser.parse_args(argv)
    try:
        evidence = load_evidence(args.evidence)
        manifest = build_manifest(evidence)
    except EvidenceInputError as exc:
        parser.error(str(exc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"version": manifest["version"], "capabilities": len(manifest["capabilities"]), "output": str(args.output)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
