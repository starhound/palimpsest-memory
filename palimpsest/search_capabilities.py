"""Content-free structural compatibility; never query admission or authority."""

from copy import deepcopy

VERSION = "search-capabilities-v1"
POLICIES = (
    "relationship_policy",
    "diversity_policy",
    "normalization_policy",
    "typo_policy",
    "expansion_policy",
)
_OPERATIONS = {
    name: {
        "supported_policy_sets": [
            [],
            *([[p] for p in POLICIES] if name != "search_page" else []),
        ],
        "interval_filters": name != "search_page",
        "interval_requires_both_bounds": False,
        "interval_with_as_of": False,
        "interval_with_policies": False,
        "as_of": True,
        "combination_refusal_code": "unsupported_argument"
        if name == "search_page"
        else "invalid_request",
    }
    for name in ("search", "search_hybrid", "search_page")
}


def capabilities():
    """Return independent JSON data without opening a database/provider."""
    from . import (
        multilingual_normalization,
        query_expansion,
        result_diversity,
        typo_fallback,
    )

    return {
        "version": VERSION,
        "query_validated": False,
        "authorization_granted": False,
        "scope": "structural_combinations_only",
        "operations": deepcopy(_OPERATIONS),
        "policies": {
            "relationship_policy": {
                "versions": ["relationship-v1"],
                "explicit_version_field": False,
            },
            "diversity_policy": {
                "versions": [
                    result_diversity.LEGACY_VERSION,
                    result_diversity.VERSION,
                    result_diversity.MODIFIER_VERSION,
                    result_diversity.INVENTORY_VERSION,
                ]
            },
            "normalization_policy": {
                "versions": [
                    multilingual_normalization.VERSION,
                    multilingual_normalization.CANONICAL_VERSION,
                ]
            },
            "typo_policy": {"versions": [typo_fallback.VERSION]},
            "expansion_policy": {
                "versions": [query_expansion.VERSION, query_expansion.WORKFLOW_VERSION]
            },
        },
        "limits": [
            "Policy values, query literals, timestamps, authorization, scope, provenance and retrieval eligibility still require actual dispatch.",
            "This inventory does not promise semantic entailment, provider availability, production activation or successful recall.",
        ],
    }


def check_combination(operation, features):
    """Conservatively check selected non-null OPTIONAL FEATURE NAMES only.

    No query/policy values, credentials or result IDs are accepted. Passing is
    necessary structural compatibility, never sufficient request validation.
    Lists/tuples are bounded before copying; arbitrary iterators are refused.
    Refusal codes match the canonical Service/HTTP class, not MCP error text.
    """
    code = None
    if not isinstance(operation, str) or operation not in _OPERATIONS:
        code = "unknown_operation"
    elif (
        not isinstance(features, (list, tuple))
        or len(features) > 8
        or any(not isinstance(field, str) for field in features)
    ):
        code = "invalid_request"
    else:
        selected = set(features)
        rules = _OPERATIONS[operation]
        policy_set = sorted(selected.intersection(POLICIES))
        interval = selected.intersection(("overlap_start", "overlap_end"))
        if selected - {*POLICIES, "as_of", "overlap_start", "overlap_end"}:
            code = "unsupported_argument"
        elif len(selected) != len(features):
            code = "invalid_request"
        elif policy_set not in rules["supported_policy_sets"] or (
            interval and not rules["interval_filters"]
        ):
            code = rules["combination_refusal_code"]
        elif interval and ("as_of" in selected or policy_set):
            code = "invalid_request"
    return {
        "version": VERSION,
        "structurally_supported": code is None,
        "query_validated": False,
        "authorization_granted": False,
        "refusal_code": code,
    }


def compatibility_help(operation):
    """CLI wording generated from the same reviewed inventory as preflight."""
    rules = _OPERATIONS[operation]
    maximum = max(map(len, rules["supported_policy_sets"]))
    return (
        f"{VERSION}: at most {('one' if maximum == 1 else str(maximum))} optional policy; "
        + (
            "open-ended intervals allowed, without as_of or optional policies."
            if rules["interval_filters"]
            else "no interval filters."
        )
        + " Structural compatibility only; policy/query validation and authorization still apply. "
        "Use search-capabilities for the complete JSON inventory."
    )
