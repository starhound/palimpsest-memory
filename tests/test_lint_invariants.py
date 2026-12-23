"""Byte-preserving schema-template guard for the first lint milestone."""

import ast
import hashlib
import json
import unittest
from pathlib import Path


class LintInvariantTests(unittest.TestCase):
    def test_vector_schema_templates_are_unchanged(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse(
            (root / "palimpsest/domains/vectors/vector_invalidation.py").read_text()
        )
        templates = [
            ast.dump(node, include_attributes=False)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Constant, ast.JoinedStr))
            and (isinstance(node, ast.JoinedStr) or isinstance(node.value, str))
        ]
        # AST serialization varies across Python versions. Compare the frozen
        # v0.10.5 source under this interpreter, not another Python's dump hash.
        baseline = ast.parse(
            (root / "tests/fixtures/vector_invalidation_v0105.py").read_text()
        )
        expected = [
            ast.dump(node, include_attributes=False)
            for node in ast.walk(baseline)
            if isinstance(node, (ast.Constant, ast.JoinedStr))
            and (isinstance(node, ast.JoinedStr) or isinstance(node.value, str))
        ]
        self.assertEqual(templates, expected)

    def test_complete_execution_policy_matches_release_baseline(self):
        from contracts.operations import REGISTRY

        fields = (
            "owner",
            "handler",
            "principal_arg",
            "result_key",
            "audit_owner",
            "error_audit",
            "redact_audit",
        )
        policy = {
            name: {field: getattr(spec, field) for field in fields}
            for name, spec in REGISTRY.items()
            if name
            not in {
                "engine_settings_read",
                "engine_settings_update",
                "code_project_overview",
                "code_incoming_calls",
                "code_outgoing_dependencies",
                "brain_map",
            }
        }
        # Source operations are additive. Pin their complete reviewed ownership;
        # never repin the older release's policy digest to hide unrelated drift.
        additions = json.loads(
            (
                Path(__file__).parent / "fixtures/knowledge_operations_v0130.json"
            ).read_text()
        )
        for name, expected in additions.items():
            self.assertEqual(
                policy.pop(name), {field: expected[field] for field in fields}, name
            )
        # Reviewed additions are checked in full before removing them from the
        # historical population. The frozen historical digest stays unchanged.
        for filename in (
            "source_disconnect_review_operations_v1.json",
            "source_access_apply_operations_v1.json",
            "source_refresh_history_operation_v1.json",
        ):
            reviewed = json.loads(
                (Path(__file__).parent / "fixtures" / filename).read_text()
            )
            for name, expected in reviewed.items():
                self.assertEqual(
                    policy.pop(name), {field: expected[field] for field in fields}, name
                )
                spec = REGISTRY[name]
                for field in (
                    "mutating",
                    "principal_required",
                    "idempotent",
                    "permission",
                ):
                    self.assertEqual(
                        getattr(spec, field), expected[field], (name, field)
                    )
                self.assertEqual(spec.args, frozenset(expected["args"]), name)
                self.assertEqual(spec.required, frozenset(expected["required"]), name)
        self.assertEqual(
            policy.pop("retrieval_policy_compare"),
            {
                "owner": "service",
                "handler": "retrieval_policy_compare",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        comparison = REGISTRY["retrieval_policy_compare"]
        self.assertFalse(comparison.mutating)
        self.assertTrue(comparison.principal_required)
        self.assertFalse(comparison.idempotent)
        self.assertEqual(comparison.permission, "diagnostic")
        # Review each new administrative contract explicitly, preserving the
        # historical digest for every pre-existing operation unchanged.
        for name, mutating, audit_owner in (
            ("freshness_policy_preview", False, "none"),
            ("freshness_policy_apply", True, "store"),
            ("retrieval_policy_rollback_preview", False, "none"),
            ("retrieval_policy_rollback_apply", True, "store"),
        ):
            self.assertEqual(
                policy.pop(name),
                {
                    "owner": "service",
                    "handler": name,
                    "principal_arg": None,
                    "result_key": None,
                    "audit_owner": audit_owner,
                    "error_audit": "none",
                    "redact_audit": False,
                },
            )
            spec = REGISTRY[name]
            self.assertEqual(spec.mutating, mutating)
            self.assertTrue(spec.principal_required)
            self.assertFalse(spec.idempotent)
            self.assertEqual(spec.permission, "admin")
        for name, mutating, audit_owner, permission in (
            ("source_policy_preview", False, "none", "read"),
            ("source_policy_apply", True, "store", "write"),
        ):
            self.assertEqual(
                policy.pop(name),
                {
                    "owner": "service",
                    "handler": name,
                    "principal_arg": None,
                    "result_key": None,
                    "audit_owner": audit_owner,
                    "error_audit": "none"
                    if name == "source_policy_preview"
                    else "service",
                    "redact_audit": False,
                },
            )
            spec = REGISTRY[name]
            self.assertEqual(spec.mutating, mutating)
            self.assertTrue(spec.principal_required)
            self.assertFalse(spec.idempotent)
            self.assertEqual(spec.permission, permission)
        self.assertEqual(
            policy.pop("session_import_preview"),
            {
                "owner": "service",
                "handler": "session_import_preview",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        handoff_preview = REGISTRY["session_import_preview"]
        self.assertFalse(handoff_preview.mutating)
        self.assertTrue(handoff_preview.principal_required)
        self.assertFalse(handoff_preview.idempotent)
        self.assertEqual(handoff_preview.permission, "read")
        for name, mutating, idempotent, audit_owner in (
            ("entity_identity_preview", False, False, "none"),
            ("entity_identity_link", True, True, "service_atomic"),
            ("entity_identity_revoke", True, True, "service_atomic"),
        ):
            self.assertEqual(
                policy.pop(name),
                {
                    "owner": "store",
                    "handler": name,
                    "principal_arg": "principal",
                    "result_key": None,
                    "audit_owner": audit_owner,
                    "error_audit": "service",
                    "redact_audit": False,
                },
            )
            spec = REGISTRY[name]
            self.assertEqual(spec.mutating, mutating)
            self.assertTrue(spec.principal_required)
            self.assertEqual(spec.idempotent, idempotent)
            self.assertEqual(spec.permission, "write" if mutating else "read")
        self.assertEqual(
            policy.pop("native_tls_inspect"),
            {
                "owner": "service",
                "handler": "native_tls_inspect",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        tls_inspection = REGISTRY["native_tls_inspect"]
        self.assertFalse(tls_inspection.mutating)
        self.assertTrue(tls_inspection.principal_required)
        self.assertFalse(tls_inspection.idempotent)
        self.assertEqual(tls_inspection.permission, "admin")
        # Inventory now forwards the authenticated server principal. Assert the
        # complete reviewed policy, then normalize ONLY that single delta for
        # the frozen release digest. Do not omit this operation from the guard.
        self.assertEqual(
            policy["list_facts"],
            {
                "owner": "store",
                "handler": "list_facts",
                "principal_arg": "principal",
                "result_key": "results",
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        # Assert the entire additive projection policy before comparing the
        # unchanged historical population. Never replace its frozen digest.
        self.assertEqual(
            policy.pop("bsc_rebuild"),
            {
                "owner": "store",
                "handler": "bsc_rebuild",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "service_atomic",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        self.assertEqual(
            policy.pop("bsc_sequence_recall"),
            {
                "owner": "store",
                "handler": "bsc_sequence_recall",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        association = REGISTRY["bsc_sequence_recall"]
        self.assertFalse(association.mutating)
        self.assertTrue(association.principal_required)
        self.assertFalse(association.idempotent)
        self.assertEqual(association.permission, "read")
        self.assertEqual(
            policy.pop("bsc_association_recall"),
            {
                "owner": "store",
                "handler": "bsc_association_recall",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        association = REGISTRY["bsc_association_recall"]
        self.assertFalse(association.mutating)
        self.assertTrue(association.principal_required)
        self.assertFalse(association.idempotent)
        self.assertEqual(association.permission, "read")
        projection = REGISTRY["bsc_rebuild"]
        self.assertTrue(projection.mutating)
        self.assertTrue(projection.principal_required)
        self.assertTrue(projection.idempotent)
        self.assertEqual(projection.permission, "write")
        # Additive discovery is fully checked; never repin the historical digest.
        self.assertEqual(
            policy.pop("search_capabilities"),
            {
                "owner": "service",
                "handler": "search_capabilities",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        capability = REGISTRY["search_capabilities"]
        self.assertFalse(capability.mutating)
        self.assertTrue(capability.principal_required)
        self.assertFalse(capability.idempotent)
        self.assertEqual(capability.permission, "read")
        self.assertEqual(
            policy.pop("code_symbol_search"),
            {
                "owner": "code_index",
                "handler": "symbol_search",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        symbol_search = REGISTRY["code_symbol_search"]
        self.assertFalse(symbol_search.mutating)
        self.assertTrue(symbol_search.principal_required)
        self.assertFalse(symbol_search.idempotent)
        self.assertEqual(symbol_search.permission, "read")
        self.assertEqual(
            policy.pop("code_scope_preview"),
            {
                "owner": "code_index",
                "handler": "scope_preview",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        scope_preview = REGISTRY["code_scope_preview"]
        self.assertFalse(scope_preview.mutating)
        self.assertTrue(scope_preview.principal_required)
        self.assertFalse(scope_preview.idempotent)
        self.assertEqual(scope_preview.permission, "read")
        self.assertEqual(
            policy.pop("code_untracked_preview"),
            {
                "owner": "code_index",
                "handler": "preview_untracked",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        untracked_preview = REGISTRY["code_untracked_preview"]
        self.assertFalse(untracked_preview.mutating)
        self.assertTrue(untracked_preview.principal_required)
        self.assertFalse(untracked_preview.idempotent)
        self.assertEqual(untracked_preview.permission, "read")
        self.assertEqual(
            policy.pop("code_untracked_index"),
            {
                "owner": "code_index",
                "handler": "index_untracked",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "service_observed",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        untracked_index = REGISTRY["code_untracked_index"]
        self.assertTrue(untracked_index.mutating)
        self.assertTrue(untracked_index.principal_required)
        self.assertFalse(untracked_index.idempotent)
        self.assertEqual(untracked_index.permission, "write")
        self.assertEqual(
            policy.pop("memory_representations"),
            {
                "owner": "service",
                "handler": "memory_representations",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        representations = REGISTRY["memory_representations"]
        self.assertFalse(representations.mutating)
        self.assertTrue(representations.principal_required)
        self.assertFalse(representations.idempotent)
        self.assertEqual(representations.permission, "read")
        self.assertEqual(representations.args, frozenset({"fact_ids"}))
        self.assertEqual(representations.required, frozenset({"fact_ids"}))
        # Registration owns admin admission, scope-bound replay and one atomic
        # audit in its Store transaction. Check the whole additive contract,
        # then retain the frozen historical population/digest unchanged.
        self.assertEqual(
            policy.pop("code_repository_register"),
            {
                "owner": "service",
                "handler": "code_repository_register",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "store",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        registration = REGISTRY["code_repository_register"]
        self.assertTrue(registration.mutating)
        self.assertTrue(registration.principal_required)
        self.assertTrue(registration.idempotent)
        self.assertEqual(registration.permission, "admin")
        registration_fields = frozenset(
            {"alias", "path", "expected_revision", "confirmed", "request_id"}
        )
        self.assertEqual(registration.args, registration_fields)
        self.assertEqual(registration.required, registration_fields)
        # Review additive repository capabilities separately; never repin the
        # immutable historical policy digest to accommodate new operations.
        additions = {
            "code_repository_unregister_preview": (
                "code_index",
                "preview_unregister_repository",
                "principal",
                "none",
                "none",
                False,
            ),
            "code_repository_unregister": (
                "service",
                "code_repository_unregister",
                None,
                "service_atomic",
                "service",
                True,
            ),
            "code_revision_snapshots": (
                "code_index",
                "revision_snapshots",
                "principal",
                "none",
                "service",
                False,
            ),
            "code_revision_compare": (
                "code_index",
                "revision_compare",
                "principal",
                "none",
                "service",
                False,
            ),
            "code_architecture_preview": (
                "code_index",
                "architecture_preview",
                "principal",
                "none",
                "service",
                False,
            ),
            "code_architecture_propose": (
                "code_index",
                "architecture_propose",
                "principal",
                "service_atomic",
                "service",
                True,
            ),
        }
        for name, (
            owner,
            handler,
            principal_arg,
            audit,
            error_audit,
            mutating,
        ) in additions.items():
            self.assertEqual(
                policy.pop(name),
                {
                    "owner": owner,
                    "handler": handler,
                    "principal_arg": principal_arg,
                    "result_key": None,
                    "audit_owner": audit,
                    "error_audit": error_audit,
                    "redact_audit": False,
                },
                name,
            )
            operation = REGISTRY[name]
            self.assertEqual(operation.mutating, mutating, name)
            self.assertTrue(operation.principal_required, name)
            self.assertFalse(operation.idempotent, name)
            self.assertEqual(
                operation.permission, "write" if mutating else "read", name
            )
        self.assertEqual(
            policy["code_index_repository"],
            {
                "owner": "code_index",
                "handler": "index_repository",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "service_observed",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        # Index history now binds the indexing principal; all other execution
        # fields remain historical. Normalize only that verified additive seam.
        policy["code_index_repository"]["principal_arg"] = None
        self.assertEqual(
            policy.pop("session_export_select"),
            {
                "owner": "service",
                "handler": "session_export_select",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        self.assertEqual(
            policy.pop("session_signature_verify"),
            {
                "owner": "service",
                "handler": "session_signature_verify",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        signature = REGISTRY["session_signature_verify"]
        self.assertFalse(signature.mutating)
        self.assertTrue(signature.principal_required)
        self.assertFalse(signature.idempotent)
        self.assertEqual(signature.permission, "read")
        export = REGISTRY["session_export_select"]
        self.assertFalse(export.mutating)
        self.assertTrue(export.principal_required)
        self.assertFalse(export.idempotent)
        self.assertEqual(export.permission, "read")
        self.assertEqual(
            policy.pop("candidate_duplicate_dismiss"),
            {
                "owner": "service",
                "handler": "candidate_duplicate_dismiss",
                "principal_arg": "principal",
                "result_key": None,
                "audit_owner": "store",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        dismissal = REGISTRY["candidate_duplicate_dismiss"]
        self.assertTrue(dismissal.mutating)
        self.assertTrue(dismissal.principal_required)
        self.assertTrue(dismissal.idempotent)
        self.assertEqual(dismissal.permission, "write")
        dismissal_fields = frozenset({"group_id", "rules_version", "request_id"})
        self.assertEqual(dismissal.args, dismissal_fields)
        self.assertEqual(dismissal.required, dismissal_fields)
        self.assertEqual(
            policy.pop("correction_batch"),
            {
                "owner": "service",
                "handler": "correction_batch",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "store",
                "error_audit": "none",
                "redact_audit": False,
            },
        )
        correction_batch = REGISTRY["correction_batch"]
        self.assertTrue(correction_batch.mutating)
        self.assertTrue(correction_batch.principal_required)
        self.assertFalse(correction_batch.idempotent)
        self.assertEqual(correction_batch.permission, "write")
        correction_batch_args = frozenset(
            {"source_turn_id", "items", "confirmed", "review_hash", "request_id"}
        )
        self.assertEqual(correction_batch.args, correction_batch_args)
        self.assertEqual(
            correction_batch.required, frozenset({"source_turn_id", "items"})
        )
        self.assertEqual(
            policy.pop("source_upload_preview"),
            {
                "owner": "service",
                "handler": "source_upload_preview",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        upload_preview = REGISTRY["source_upload_preview"]
        self.assertFalse(upload_preview.mutating)
        self.assertTrue(upload_preview.principal_required)
        self.assertFalse(upload_preview.idempotent)
        self.assertEqual(upload_preview.permission, "read")
        self.assertEqual(
            upload_preview.args,
            frozenset(
                {
                    "filename",
                    "mime_type",
                    "content_b64",
                    "source_id",
                    "expected_generation",
                }
            ),
        )
        self.assertEqual(
            upload_preview.required, frozenset({"filename", "mime_type", "content_b64"})
        )
        self.assertEqual(
            policy.pop("candidate_review_preview"),
            {
                "owner": "service",
                "handler": "candidate_review_preview",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "store",
                "error_audit": "service",
                "redact_audit": False,
            },
        )
        preview = REGISTRY["candidate_review_preview"]
        self.assertTrue(preview.mutating)
        self.assertTrue(preview.principal_required)
        self.assertFalse(preview.idempotent)
        self.assertEqual(preview.permission, "write")
        self.assertEqual(preview.args, frozenset({"id"}))
        self.assertEqual(preview.required, frozenset({"id"}))
        policy["list_facts"]["principal_arg"] = None
        self.assertEqual(
            hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
            "c589a3b1a7f29dfe9640fdf19eaac47dc0ac48f43b41d0bbf6b8fbbd645893e0",
        )

        self.assertEqual(REGISTRY["engine_settings_read"].owner, "service")
        self.assertEqual(REGISTRY["engine_settings_update"].owner, "service")
        self.assertEqual(REGISTRY["engine_settings_update"].audit_owner, "store")
        rollback_preview = REGISTRY["retrieval_policy_rollback_preview"]
        self.assertEqual(
            rollback_preview.args,
            frozenset(
                {
                    "target_policy",
                    "query",
                    "limit",
                    "candidate_limit",
                    "work_limit",
                    "sql_step_limit",
                    "as_of",
                    "prefetch",
                }
            ),
        )
        rollback_apply = REGISTRY["retrieval_policy_rollback_apply"]
        self.assertEqual(
            rollback_apply.args, frozenset({"expected_policy_revision", "review_token"})
        )
        self.assertTrue(rollback_apply.mutating)
        self.assertFalse(rollback_apply.idempotent)

    def test_inventory_policy_guard_rejects_missing_principal_and_neighbor_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        # Deliberately corrupt each reviewed field without editing production.
        # Each mutation must be rejected by the same complete-policy gate.
        for field, value in {
            "owner": "service",
            "handler": "inspect",
            "principal_arg": None,
            "result_key": None,
            "audit_owner": "store",
            "error_audit": "none",
            "redact_audit": True,
        }.items():
            with self.subTest(field=field):
                altered = replace(REGISTRY["list_facts"], **{field: value})
                with patch.dict(REGISTRY, {"list_facts": altered}):
                    with self.assertRaises(AssertionError):
                        self.test_complete_execution_policy_matches_release_baseline()
        # The unrelated frozen population is still protected too.
        with patch.dict(
            REGISTRY,
            {"search": replace(REGISTRY["search"], principal_arg=None)},
        ):
            with self.assertRaises(AssertionError):
                self.test_complete_execution_policy_matches_release_baseline()

    def test_projection_policy_guard_rejects_each_reviewed_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        for field, value in {
            "owner": "service",
            "handler": "inspect",
            "principal_arg": None,
            "result_key": "results",
            "audit_owner": "none",
            "error_audit": "none",
            "redact_audit": True,
            "mutating": False,
            "principal_required": False,
            "idempotent": False,
            "permission": "read",
        }.items():
            with self.subTest(field=field):
                altered = replace(REGISTRY["bsc_rebuild"], **{field: value})
                with patch.dict(REGISTRY, {"bsc_rebuild": altered}):
                    with self.assertRaises(AssertionError):
                        self.test_complete_execution_policy_matches_release_baseline()

    def test_project_overview_has_explicit_read_only_service_policy(self):
        from contracts.operations import REGISTRY

        spec = REGISTRY["code_project_overview"]
        self.assertEqual(
            {
                field: getattr(spec, field)
                for field in (
                    "owner",
                    "handler",
                    "principal_arg",
                    "result_key",
                    "audit_owner",
                    "error_audit",
                    "redact_audit",
                )
            },
            {
                "owner": "service",
                "handler": "code_project_overview",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )

    def test_incoming_calls_has_explicit_read_only_service_policy(self):
        from contracts.operations import REGISTRY

        spec = REGISTRY["code_incoming_calls"]
        self.assertEqual(
            {
                field: getattr(spec, field)
                for field in (
                    "owner",
                    "handler",
                    "principal_arg",
                    "result_key",
                    "audit_owner",
                    "error_audit",
                    "redact_audit",
                )
            },
            {
                "owner": "service",
                "handler": "code_incoming_calls",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )

    def test_outgoing_dependencies_has_explicit_read_only_service_policy(self):
        from contracts.operations import REGISTRY

        spec = REGISTRY["code_outgoing_dependencies"]
        self.assertEqual(
            {
                field: getattr(spec, field)
                for field in (
                    "owner",
                    "handler",
                    "principal_arg",
                    "result_key",
                    "audit_owner",
                    "error_audit",
                    "redact_audit",
                )
            },
            {
                "owner": "service",
                "handler": "code_outgoing_dependencies",
                "principal_arg": None,
                "result_key": None,
                "audit_owner": "none",
                "error_audit": "service",
                "redact_audit": False,
            },
        )

    def test_brain_map_has_explicit_read_only_service_policy(self):
        from contracts.operations import REGISTRY

        spec = REGISTRY["brain_map"]
        self.assertEqual(
            (
                spec.owner,
                spec.handler,
                spec.principal_arg,
                spec.result_key,
                spec.audit_owner,
                spec.error_audit,
                spec.redact_audit,
            ),
            ("service", "brain_map", None, None, "none", "service", False),
        )


class AssociationPolicyInvariantTests(unittest.TestCase):
    def test_association_guard_rejects_every_reviewed_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        for field, value in {
            "owner": "service",
            "handler": "inspect",
            "principal_arg": None,
            "result_key": "results",
            "audit_owner": "store",
            "error_audit": "none",
            "redact_audit": True,
            "mutating": True,
            "principal_required": False,
            "idempotent": True,
            "permission": "write",
        }.items():
            with self.subTest(field=field):
                with patch.dict(
                    REGISTRY,
                    {
                        "bsc_association_recall": replace(
                            REGISTRY["bsc_association_recall"], **{field: value}
                        )
                    },
                ):
                    with self.assertRaises(AssertionError):
                        LintInvariantTests(
                            "test_complete_execution_policy_matches_release_baseline"
                        ).test_complete_execution_policy_matches_release_baseline()


class SequencePolicyInvariantTests(unittest.TestCase):
    def test_sequence_guard_rejects_every_reviewed_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        for field, value in {
            "owner": "service",
            "handler": "inspect",
            "principal_arg": None,
            "result_key": "results",
            "audit_owner": "store",
            "error_audit": "none",
            "redact_audit": True,
            "mutating": True,
            "principal_required": False,
            "idempotent": True,
            "permission": "write",
        }.items():
            with self.subTest(field=field):
                with patch.dict(
                    REGISTRY,
                    {
                        "bsc_sequence_recall": replace(
                            REGISTRY["bsc_sequence_recall"], **{field: value}
                        )
                    },
                ):
                    with self.assertRaises(AssertionError):
                        LintInvariantTests(
                            "test_complete_execution_policy_matches_release_baseline"
                        ).test_complete_execution_policy_matches_release_baseline()


class CapabilityPolicyInvariantTests(unittest.TestCase):
    def test_capability_guard_passes_baseline_then_refuses_each_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        gate = LintInvariantTests(
            "test_complete_execution_policy_matches_release_baseline"
        ).test_complete_execution_policy_matches_release_baseline
        gate()  # A universally failing baseline cannot certify drift detection.
        for field, value in {
            "owner": "store",
            "handler": "inspect",
            "principal_arg": "principal",
            "result_key": "results",
            "audit_owner": "store",
            "error_audit": "service",
            "redact_audit": True,
            "mutating": True,
            "principal_required": False,
            "idempotent": True,
            "permission": "write",
        }.items():
            with self.subTest(field=field):
                with patch.dict(
                    REGISTRY,
                    {
                        "search_capabilities": replace(
                            REGISTRY["search_capabilities"], **{field: value}
                        )
                    },
                ):
                    with self.assertRaises(AssertionError):
                        gate()


class FreshnessPolicyInvariantTests(unittest.TestCase):
    def test_freshness_guard_refuses_every_reviewed_security_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        for name in (
            "freshness_policy_preview",
            "freshness_policy_apply",
            "retrieval_policy_rollback_preview",
            "retrieval_policy_rollback_apply",
            "retrieval_policy_compare",
        ):
            original = REGISTRY[name]
            for field, value in {
                "owner": "store",
                "handler": "inspect",
                "principal_arg": "principal",
                "result_key": "results",
                "audit_owner": "service_observed",
                "error_audit": "service",
                "redact_audit": True,
                "mutating": not original.mutating,
                "principal_required": False,
                "idempotent": True,
                "permission": "read",
            }.items():
                with (
                    self.subTest(name=name, field=field),
                    patch.dict(REGISTRY, {name: replace(original, **{field: value})}),
                    self.assertRaises(AssertionError),
                ):
                    LintInvariantTests(
                        "test_complete_execution_policy_matches_release_baseline"
                    ).test_complete_execution_policy_matches_release_baseline()


class RegistrationPolicyInvariantTests(unittest.TestCase):
    def test_registration_guard_admits_baseline_and_refuses_security_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        gate = LintInvariantTests(
            "test_complete_execution_policy_matches_release_baseline"
        ).test_complete_execution_policy_matches_release_baseline
        gate()
        for field, value in {
            "owner": "store",
            "handler": "inspect",
            "principal_arg": "principal",
            "result_key": "results",
            "audit_owner": "service_observed",
            "error_audit": "service",
            "redact_audit": True,
            "mutating": False,
            "principal_required": False,
            "idempotent": False,
            "permission": "read",
            "args": frozenset({"alias"}),
            "required": frozenset({"alias"}),
        }.items():
            with (
                self.subTest(field=field),
                patch.dict(
                    REGISTRY,
                    {
                        "code_repository_register": replace(
                            REGISTRY["code_repository_register"], **{field: value}
                        )
                    },
                ),
                self.assertRaises(AssertionError),
            ):
                gate()


class SourceReviewPolicyInvariantTests(unittest.TestCase):
    def test_source_review_guard_refuses_security_field_drift(self):
        from dataclasses import replace
        from unittest.mock import patch

        from contracts.operations import REGISTRY

        gate = LintInvariantTests(
            "test_complete_execution_policy_matches_release_baseline"
        ).test_complete_execution_policy_matches_release_baseline
        gate()
        for name in (
            "source_disconnect_preview",
            "source_disconnect_apply",
            "source_account_disconnect_preview",
            "source_account_disconnect",
            "source_access_apply",
        ):
            original = REGISTRY[name]
            for field, value in {
                "owner": "store",
                "handler": "inspect",
                "principal_arg": "principal",
                "result_key": "results",
                "audit_owner": "service_atomic",
                "error_audit": "none",
                "redact_audit": True,
                "mutating": not original.mutating,
                "principal_required": False,
                "idempotent": True,
                "permission": "admin",
                "args": frozenset({"unreviewed"}),
                "required": frozenset(),
            }.items():
                with self.subTest(operation=name, field=field):
                    with patch.dict(
                        REGISTRY, {name: replace(original, **{field: value})}
                    ):
                        with self.assertRaises(AssertionError):
                            gate()
