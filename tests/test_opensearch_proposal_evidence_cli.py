"""Protected proposal evidence key CLI preflight and aggregate wiring contract."""
from __future__ import annotations

import hashlib
import io
import os
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from adapters import palimpsest_mcp_http
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from tests.test_opensearch_attribution_cli import CliFixture
from tests.test_opensearch_protected_review import SearchFixture


class ProtectedProposalEvidenceCliTests(CliFixture):
    def setUp(self):
        super().setUp()
        self.proposal_key = self.home / "proposal-evidence-key"
        self.proposal_key.write_bytes(
            hashlib.sha256(b"synthetic-cli-proposal-evidence-key").digest())
        self.proposal_key.chmod(0o600)
        self.no_http = self.stack.enter_context(patch.object(
            NativeOpenSearchVectorStore, "_request",
            side_effect=AssertionError("preflight must do no HTTP")))

    def protected_args(self, key=None, index="synthetic-proposal-candidates"):
        return ("--protected-review",
                "--authority-candidate-index", index,
                "--authority-proposal-evidence-key-file",
                str(self.proposal_key if key is None else key))

    def test_protected_serving_requires_candidate_index_and_evidence_key_file(self):
        self.rejected("requires --authority-candidate-index",
                      "--protected-review",
                      "--authority-proposal-evidence-key-file", str(self.proposal_key))
        self.rejected("requires --authority-proposal-evidence-key-file",
                      "--protected-review",
                      "--authority-candidate-index", "synthetic-proposal-candidates")
        self.rejected("requires OpenSearch protected review",
                      "--authority-proposal-evidence-key-file", str(self.proposal_key))

    def test_evidence_key_file_is_read_privately_before_authority_construction(self):
        # Invalid private-file contract is refused before any authority work.
        bad = self.home / "bad-proposal-key"
        bad.write_bytes(b"x" * 31)
        bad.chmod(0o600)
        self.rejected("operator-owned private raw 32-byte key file",
                      *self.protected_args(key=bad))
        os.chmod(self.proposal_key, 0o644)
        self.rejected("operator-owned private raw 32-byte key file",
                      *self.protected_args())
        os.chmod(self.proposal_key, 0o600)

        with patch(
                "palimpsest.opensearch_authority.OpenSearchAuthority.from_environment",
                side_effect=ValueError("synthetic preflight stop")):
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit) as caught:
                self.cli(*self.protected_args())
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("synthetic preflight stop", error.getvalue())
            self.assertNotIn(str(self.proposal_key), error.getvalue())

    def test_authority_candidates_wires_the_dedicated_evidence_key(self):
        backend = SearchFixture("protected-candidates", cluster="protected-cluster",
                                index_uuid="candidate-index")
        store = SimpleNamespace(namespace="synthetic", workspace="protected", backend=backend)
        key = hashlib.sha256(b"synthetic-cli-proposal-evidence-key").digest()
        service = palimpsest_mcp_http._authority_candidates(
            store, "synthetic-proposal-candidates", evidence_key=key)
        self.assertEqual(service.aggregates._evidence_secret, key)
        self.assertIsNone(palimpsest_mcp_http._authority_candidates(store, None))


if __name__ == "__main__":
    unittest.main()
