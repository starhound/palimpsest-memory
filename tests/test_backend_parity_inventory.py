"""Acceptance inventory for the deliberately narrower OpenSearch authority."""

from scripts.backend_parity_inventory import build_inventory, full_parity_claim_blockers
import unittest


def test_inventory_uses_registered_surfaces_and_reports_name_overlap_nuance():
    inventory = build_inventory(
        public_tools=[
            {"name": "memory_search_hybrid", "inputSchema": {"properties": {"query": {}, "as_of": {}}}},
            {"name": "memory_remember", "inputSchema": {"properties": {"content": {}, "source": {}}}},
        ],
        authority_tools=[
            {"name": "memory_search_hybrid", "inputSchema": {"properties": {"query": {}, "limit": {}, "prefetch": {}}}},
            {"name": "memory_remember", "inputSchema": {"properties": {"content": {}, "source": {}, "category": {}, "request_id": {}}}},
        ],
        unverified_capabilities=["revision_history", "background_capture"],
    )

    assert inventory["public_tool_names"] == ["memory_remember", "memory_search_hybrid"]
    assert inventory["authority_tool_names"] == ["memory_remember", "memory_search_hybrid"]
    assert inventory["authority_only_tools"] == []
    assert inventory["public_only_tools"] == []
    assert {row["name"] for row in inventory["shared_name_contract_differences"]} == {
        "memory_remember", "memory_search_hybrid"
    }
    assert full_parity_claim_blockers(inventory) == [
        "same-name contract differs: memory_remember",
        "same-name contract differs: memory_search_hybrid",
        "unverified capability: background_capture",
        "unverified capability: revision_history",
    ]


def test_inventory_exposes_claim_gate_state():
    inventory = build_inventory(
        public_tools=[], authority_tools=[],
        unverified_capabilities=["candidate_review"],
    )
    assert inventory["full_parity_claim_allowed"] is False


def test_full_parity_claim_is_blocked_by_unverified_capabilities():
    inventory = build_inventory(
        public_tools=[], authority_tools=[],
        unverified_capabilities=["candidate_review"],
    )
    assert full_parity_claim_blockers(inventory) == ["unverified capability: candidate_review"]


def test_verified_inventory_has_no_full_parity_blockers():
    inventory = build_inventory(
        public_tools=[], authority_tools=[], unverified_capabilities=[],
    )
    assert full_parity_claim_blockers(inventory) == []


def load_tests(_loader, _tests, _pattern):
    return unittest.TestSuite(unittest.FunctionTestCase(test) for test in (
        test_inventory_uses_registered_surfaces_and_reports_name_overlap_nuance,
        test_inventory_exposes_claim_gate_state,
        test_full_parity_claim_is_blocked_by_unverified_capabilities,
        test_verified_inventory_has_no_full_parity_blockers,
    ))
