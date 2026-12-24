"""PR7 AC4: full public-only surface classification and client coverage."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import authority_client
from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from scripts import ac4_surface_classification as classification
from scripts.backend_parity_inventory import collect_inventory

ROOT = Path(__file__).resolve().parents[1]
CLASSES = {
    "authority_equivalent",
    "authority_conditional",
    "authority_substitute",
    "local_subsystem_non_goal",
}
SEMANTIC_KINDS = {
    "authority_required_optimistic_revision",
    "authority_revision_guard_and_field_rename",
    "backend_specific_policy_version",
    "authority_narrowed_control_surface",
    "authority_content_free_retention_check",
}


def _report():
    return collect_inventory()


def _canonical_tools(names, registry):
    from adapters.contract_parity import resolve_mcp_to_canon

    result = {}
    for name in names:
        canonical, _ = resolve_mcp_to_canon(name, registry)
        result.setdefault(canonical or f"compound:{name}", set()).add(name)
    return result


class SurfaceClassificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _report()
        cls.contract = json.loads(
            (ROOT / "contracts" / "ac4_surface_classification.json").read_text()
        )
        from contracts.operations import REGISTRY

        cls.registry = REGISTRY
        cls.rows = {row["canonical"]: row for row in cls.contract["operations"]}

    def test_every_public_only_registration_is_classified_exactly_once(self):
        live = set(self.report["inventory"]["public_only_tools"])
        declared = [tool for row in self.contract["operations"] for tool in row["mcp_tools"]]
        self.assertEqual(len(live), 156)
        self.assertEqual(len(declared), len(set(declared)))
        self.assertEqual(set(declared), live)
        self.assertEqual(self.contract["surface"]["public_only_registrations"], 156)

    def test_no_registration_is_left_unclassified(self):
        for row in self.contract["operations"]:
            self.assertIn(row["classification"], CLASSES, row["canonical"])
            self.assertTrue(row["reason"], row["canonical"])

    def test_every_operation_traces_to_a_handler_except_the_compound_tool(self):
        for row in self.contract["operations"]:
            if row["canonical"].startswith("compound:"):
                self.assertIsNone(row["handler"])
                continue
            self.assertIsNotNone(row["handler"], row["canonical"])
            self.assertTrue((ROOT / row["handler_module"]).is_file(), row["canonical"])
            self.assertIsInstance(row["handler_line"], int, row["canonical"])

    def test_authority_equivalence_matches_the_live_registration_sets(self):
        default = _canonical_tools(
            self.report["inventory"]["authority_tool_names"], self.registry
        )
        opt_in = _canonical_tools(
            self.report["opt_in_authority_inventory"]["authority_tool_names"], self.registry
        )
        for row in self.contract["operations"]:
            canonical = row["canonical"]
            if row["classification"] == "authority_equivalent":
                self.assertTrue(
                    canonical in default or canonical in opt_in, canonical
                )
                expected = set(default.get(canonical, set())) | set(
                    opt_in.get(canonical, set())
                )
                self.assertEqual(set(row["authority_tools"]), expected, canonical)
            else:
                self.assertFalse(
                    canonical in default or canonical in opt_in, canonical
                )

    def test_non_goals_name_an_owned_subsystem_and_are_not_authority_claimable(self):
        groups = {
            group["subsystem"]: set(group["tools"])
            for group in classification.NON_GOALS.values()
        }
        claimed = set().union(*groups.values())
        for row in self.contract["operations"]:
            if row["classification"] != "local_subsystem_non_goal":
                continue
            self.assertIn(row["subsystem"], groups, row["canonical"])
            if row["canonical"].startswith("compound:"):
                self.assertIn(row["canonical"], classification.COMPOUND_NON_GOALS)
            else:
                self.assertIn(row["canonical"], groups[row["subsystem"]], row["canonical"])
        # No tool may be both a non-goal and a covered authority contract.
        covered = {
            canonical
            for canonical, row in self.rows.items()
            if row["classification"] == "authority_equivalent"
        }
        self.assertFalse(claimed & covered)

    def test_checked_contract_matches_the_live_classification(self):
        current = json.dumps(classification.build_classification(), indent=2, sort_keys=True) + "\n"
        self.assertEqual((ROOT / "contracts" / "ac4_surface_classification.json").read_text(), current)
        self.assertEqual(
            self.contract["surface"]["canonical_operations"], len(self.contract["operations"])
        )


class SharedSchemaSemanticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _report()
        cls.semantics = json.loads(
            (ROOT / "contracts" / "ac4_shared_schema_semantics.json").read_text()
        )
        cls.entries = {row["tool"]: row for row in cls.semantics["shared_schema_differences"]}
        cls.live = {
            row["name"]: row
            for row in cls.report["inventory"]["shared_name_contract_differences"]
        }

    def test_every_live_shared_difference_has_one_resolution(self):
        self.assertEqual(set(self.live), set(self.entries))
        self.assertEqual(len(self.entries), 6)

    def test_resolutions_are_known_semantic_kinds_with_existing_evidence(self):
        for tool, row in self.entries.items():
            self.assertIn(row["kind"], SEMANTIC_KINDS, tool)
            self.assertTrue(row["resolution"], tool)
            self.assertTrue(row["evidence"], tool)
            for citation in row["evidence"]:
                path = citation.split(":", 1)[0]
                self.assertTrue((ROOT / path).is_file(), citation)

    def test_revision_guards_are_required_by_the_authority_and_typed_client(self):
        for tool in ("memory_correct", "memory_forget", "memory_set_retention"):
            authority = self.live[tool]["authority_schema"]
            self.assertIn("expected_revision", authority["required"], tool)
            self.assertNotIn("expected_revision", self.live[tool]["public_schema"].get("required", []))
            self.assertIn("expected_revision", self.entries[tool]["resolution"])

    def test_retention_policy_versions_are_backend_specific_and_validated(self):
        entry = self.entries["memory_retention_preview"]
        self.assertEqual(entry["kind"], "backend_specific_policy_version")
        public = self.live["memory_retention_preview"]["public_schema"]["properties"]["policy_version"]["default"]
        authority = self.live["memory_retention_preview"]["authority_schema"]["properties"]["policy_version"]["default"]
        self.assertNotEqual(public, authority)
        source = (ROOT / "palimpsest" / "domains" / "opensearch" / "authority.py").read_text()
        self.assertIn("unsupported retention policy version", source)

    def test_authority_search_controls_are_a_validated_subset(self):
        entry = self.entries["memory_search_hybrid"]
        self.assertEqual(entry["kind"], "authority_narrowed_control_surface")
        public = self.live["memory_search_hybrid"]["public_schema"]["properties"]
        authority = self.live["memory_search_hybrid"]["authority_schema"]["properties"]
        self.assertLess(set(authority), set(public))
        self.assertEqual(authority["limit"]["default"], 5)
        self.assertNotIn("diversity_policy", authority)


class AuthorityClientCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        report = _report()
        cls.registered = set(report["inventory"]["authority_tool_names"]) | set(
            report["opt_in_authority_inventory"]["authority_tool_names"]
        )

    def test_every_registered_authority_tool_is_typed_or_explicitly_raw_only(self):
        typed = authority_client.TYPED_AUTHORITY_TOOLS
        raw = authority_client.RAW_ONLY_AUTHORITY_TOOLS
        self.assertFalse(typed & raw)
        self.assertFalse(self.registered - typed - raw)
        self.assertFalse(typed - self.registered)
        # Document tools only exist when the memory_documents runtime is supplied.
        self.assertEqual(raw - self.registered, {"memory_document", "memory_doc_sync"})

    def test_new_methods_dispatch_exact_registered_tool_names_and_arguments(self):
        client = object.__new__(AuthorityClient)
        cases = [
            ("audit_verify", (), {}, "memory_audit_verify", {},
             {"valid": True, "event_count": 0}),
            ("attribution_receipt", ("a" * 64,), {}, "memory_attribution_receipt",
             {"attribution_id": "a" * 64}, {"id": "a" * 64}),
            ("conflict_explain", ("a" * 32, "b" * 32), {}, "memory_conflict_explain",
             {"left": "a" * 32, "right": "b" * 32},
             {"decision": "abstain", "automatic_selection": False}),
            ("evidence_list", (), {"limit": 10}, "memory_evidence_list",
             {"limit": 10, "after": None, "include_ineligible": False},
             {"results": [], "content_included": False}),
            ("candidate_list", (), {"state": "pending"}, "candidate_list",
             {"state": "pending", "limit": 20, "after": None}, {"ok": True}),
            ("capture_consent_history", (), {"limit": 5}, "capture_consent_history",
             {"limit": 5}, {"ok": True}),
            ("source_documents", ("s" * 8,), {}, "source_documents", {"source_id": "s" * 8},
             {"documents": []}),
            ("source_document", ("s" * 8, "doc"), {}, "source_document",
             {"source_id": "s" * 8, "document_id": "doc"}, {"id": "doc"}),
        ]
        for method, args, kwargs, tool, expected, result in cases:
            with self.subTest(method=method):
                with patch.object(AuthorityClient, "call", return_value=result) as call:
                    getattr(client, method)(*args, **kwargs)
                    call.assert_called_with(tool, expected)

    def test_new_methods_validate_before_any_dispatch(self):
        client = object.__new__(AuthorityClient)
        invalid = [
            ("conflict_explain", ("a" * 32, "a" * 32), {}),
            ("attribution_receipt", ("short",), {}),
            ("evidence_list", (), {"limit": 0}),
            ("candidate_list", (), {"state": "unknown"}),
            ("capture_consent_set", (), {
                "state": "active", "denied_categories": [], "retention": "durable",
                "existing_history": "retain", "source": "test", "expected_version": -1,
            }),
            ("source_document", ("s" * 8, ""), {}),
        ]
        with patch.object(AuthorityClient, "call") as call:
            for method, args, kwargs in invalid:
                with self.subTest(method=method):
                    with self.assertRaises((ValueError, AuthorityClientError)):
                        getattr(client, method)(*args, **kwargs)
                    call.assert_not_called()

    def test_read_lane_methods_use_the_read_credential(self):
        client = AuthorityClient("http://127.0.0.1:9200/mcp", "ns", "ws",
                                 "r" * 32, "w" * 32)
        with patch.object(AuthorityClient, "health") as health, \
                patch.object(AuthorityClient, "_rpc", return_value={
                    "valid": True, "event_count": 1}) as rpc:
            client.audit_verify()
        health.assert_not_called()
        self.assertEqual(rpc.call_args.args[2], "r" * 32)

    def test_write_lane_methods_use_the_write_credential_first(self):
        client = AuthorityClient("http://127.0.0.1:9200/mcp", "ns", "ws",
                                 "r" * 32, "w" * 32)
        results = {
            "candidate_approve": {"ok": True},
            "capture_consent_inspect": {"state": "active"},
            "memory_audit_checkpoint": {"payload": {}, "signature": "sig"},
        }
        with patch.object(AuthorityClient, "health") as health, \
                patch.object(AuthorityClient, "_rpc",
                             side_effect=lambda tool, arguments, token: results[tool]) as rpc:
            client.candidate_approve("candidate-1", "c" * 64, request_id="req-1")
            client.capture_consent_inspect()
            client.audit_checkpoint()
        self.assertEqual(health.call_count, 3)
        for call in health.call_args_list:
            self.assertEqual(call.kwargs, {"write": True})
        for call in rpc.call_args_list:
            self.assertEqual(call.args[2], "w" * 32)

    def test_malformed_authority_envelopes_fail_closed(self):
        client = object.__new__(AuthorityClient)
        with patch.object(AuthorityClient, "call", return_value={"valid": "yes"}):
            with self.assertRaises(AuthorityClientError):
                client.audit_verify()
        with patch.object(AuthorityClient, "call", return_value={"id": "other"}):
            with self.assertRaises(AuthorityClientError):
                client.attribution_receipt("a" * 64)


if __name__ == "__main__":
    unittest.main()
