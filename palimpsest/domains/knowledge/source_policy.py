"""Bounded source indexing policy values stored in attached binding metadata."""

import json
import re
from fnmatch import fnmatchcase

from contracts.operations import ContractError

POLICY_VERSION = 1
INTERNAL_KEY = "_palimpsest_internal"
POLICY_LIMIT = 32
TEXT_LIMIT = 256


def default_policy():
    return {"version": POLICY_VERSION, "include_prefixes": [], "exclude_patterns": []}


def _relative_path(value, *, label):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > TEXT_LIMIT
        or value.startswith("/")
        or "\\" in value
        or re.match(r"^[A-Za-z]:", value)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ContractError(f"{label} must be a bounded relative path")
    parts = []
    for part in value.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ContractError(f"{label} cannot traverse parent paths")
        parts.append(part)
    if not parts:
        raise ContractError(f"{label} must identify a nonempty relative path")
    return "/".join(parts)


def _pattern(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > TEXT_LIMIT
        or value.startswith("/")
        or "\\" in value
        or re.match(r"^[A-Za-z]:", value)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ContractError("exclude pattern must be a bounded relative glob")
    if any(part == ".." for part in value.split("/")):
        raise ContractError("exclude pattern cannot traverse parent paths")
    index = 0
    while index < len(value):
        if value[index] == "[":
            end = value.find("]", index + 1)
            if end < 0 or end == index + 1 or "[" in value[index + 1 : end]:
                raise ContractError("exclude pattern has an invalid character class")
            index = end
        index += 1
    return value


def normalize_policy(value):
    if not isinstance(value, dict) or set(value) != {
        "version",
        "include_prefixes",
        "exclude_patterns",
    }:
        raise ContractError("proposed_policy must contain version, include_prefixes, and exclude_patterns")
    if type(value["version"]) is not int or value["version"] != POLICY_VERSION:
        raise ContractError("unsupported source indexing policy version")
    includes = value["include_prefixes"]
    excludes = value["exclude_patterns"]
    if not isinstance(includes, list) or len(includes) > POLICY_LIMIT:
        raise ContractError("include_prefixes must be a bounded list")
    if not isinstance(excludes, list) or len(excludes) > POLICY_LIMIT:
        raise ContractError("exclude_patterns must be a bounded list")
    normalized_includes = [_relative_path(item, label="include prefix") for item in includes]
    normalized_excludes = [_pattern(item) for item in excludes]
    if len(set(normalized_includes)) != len(normalized_includes):
        raise ContractError("include_prefixes must not contain duplicates")
    if len(set(normalized_excludes)) != len(normalized_excludes):
        raise ContractError("exclude_patterns must not contain duplicates")
    return {
        "version": POLICY_VERSION,
        "include_prefixes": sorted(normalized_includes),
        "exclude_patterns": sorted(normalized_excludes),
    }


def policy_matches(path, policy):
    """Return whether a safe indexed relative path is admitted by this policy."""
    if not policy["include_prefixes"] and not policy["exclude_patterns"]:
        return True
    relative = _relative_path(path, label="indexed path")
    includes = policy["include_prefixes"]
    if includes and not any(
        relative == prefix or relative.startswith(prefix + "/")
        for prefix in includes
    ):
        return False
    return not any(fnmatchcase(relative, pattern) for pattern in policy["exclude_patterns"])


def policy_is_narrowing(current, proposed):
    """Conservatively prove subset-only changes; uncertain glob changes are not."""
    current_includes = current["include_prefixes"]
    proposed_includes = proposed["include_prefixes"]
    if current_includes:
        include_subset = bool(proposed_includes) and all(
            any(
                new == old or new.startswith(old + "/")
                for old in current_includes
            )
            for new in proposed_includes
        )
    else:
        include_subset = True
    exclusions_only_grow = set(proposed["exclude_patterns"]).issuperset(
        current["exclude_patterns"]
    )
    return include_subset and exclusions_only_grow


def unpack_selection(raw):
    try:
        selection = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise ContractError("attached source selection metadata is unavailable") from None
    if not isinstance(selection, dict):
        raise ContractError("attached source selection metadata is unavailable")
    internal = selection.pop(INTERNAL_KEY, None)
    if internal is None:
        return selection, default_policy(), False
    if (
        not isinstance(internal, dict)
        or set(internal) != {"indexing_policy", "full_reconciliation_required"}
        or type(internal["full_reconciliation_required"]) is not bool
    ):
        raise ContractError("attached source policy metadata is unavailable")
    policy = normalize_policy(internal["indexing_policy"])
    return selection, policy, internal["full_reconciliation_required"]


def pack_selection(selection, policy, full_reconciliation_required):
    output = dict(selection)
    if INTERNAL_KEY in output:
        raise ContractError("provider selection uses a reserved metadata key")
    output[INTERNAL_KEY] = {
        "indexing_policy": normalize_policy(policy),
        "full_reconciliation_required": bool(full_reconciliation_required),
    }
    return json.dumps(output, sort_keys=True, separators=(",", ":"))


def public_revision(value, *, provider):
    """Report stored Git commit identities without interpreting cloud cursors."""
    if (
        provider in {"local_git", "github", "gitlab"}
        and isinstance(value, str)
        and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value)
    ):
        return value.lower(), "verified_commit"
    return None, "not_publicly_reported"
