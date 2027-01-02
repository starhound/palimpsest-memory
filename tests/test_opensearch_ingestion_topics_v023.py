"""Synthetic current-source checks, not a live OpenSearch qualification."""

import copy
import unittest
from dataclasses import replace
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority

from palimpsest.domains.opensearch import ingestion_topics as hints
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class OpenSearchIngestionTopicTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.authority = OpenSearchAuthority(
            self.backend, Embeddings(), "synthetic", "topic-v023"
        )
        self.authority.initialize()
        self.accepted = self.authority.remember(
            "Project: Cedar Atlas. Mira Sol reviewed Kepler Grove. Antenna telemetry routing.",
            source="fixture",
            request_id="topic-v023-seed",
        )

    def derive(self, row):
        return hints.derive_ingestion_topics(self.authority, row, enabled=True)

    def test_opt_in_uses_two_realtime_reads_without_search_or_writes(self):
        before = copy.deepcopy(self.backend.documents)
        with patch.object(
            self.backend, "_request", wraps=self.backend._request
        ) as requests:
            for enabled in (False, 1, "yes"):
                self.assertIsNone(
                    hints.derive_ingestion_topics(
                        self.authority, self.accepted, enabled=enabled
                    )
                )
            requests.assert_not_called()
            proposal = self.derive(self.accepted)
        paths = [call.args[1].split("?")[0] for call in requests.call_args_list]
        self.assertNotIn("/_search", paths)
        self.assertEqual(paths.count("/_mget"), 2)
        self.assertEqual(self.backend.documents, before)
        self.assertEqual(
            (proposal.record_id, proposal.revision), (self.accepted["id"], 1)
        )
        self.assertEqual(proposal.status, "pending")
        self.assertFalse(proposal.recallable)
        self.assertEqual(proposal.project, "Cedar Atlas")
        self.assertTrue(proposal.topics)
        self.assertTrue(proposal.relationships)
        self.assertTrue(
            all(h.relation == "co-mentioned" for h in proposal.relationships)
        )

    def test_identical_documents_on_another_index_do_not_revalidate(self):
        proposal = self.derive(self.accepted)
        backend = copy.deepcopy(self.backend)
        backend.index_uuid = "index-b"
        other = OpenSearchAuthority(backend, Embeddings(), "synthetic", "topic-v023")
        self.assertEqual(
            other._recall_current_source(proposal.record_id), self.accepted
        )
        self.assertFalse(hints.revalidate_ingestion_proposal(other, proposal))

    def test_forged_binding_is_rejected(self):
        for change in (
            dict(content="forged"),
            dict(workspace="other"),
            dict(namespace="other"),
            dict(updated_at="wrong"),
            dict(revision=True),
            dict(entities=[]),
            dict(status="deleted"),
        ):
            with self.subTest(change=change):
                self.assertIsNone(self.derive(dict(self.accepted, **change)))

    def test_current_eligibility_not_inspectability(self):
        for opts in (
            dict(source="canary"),
            dict(source="fixture", t_valid="2099-01-01T00:00:00Z"),
        ):
            with self.subTest(opts=opts):
                row = self.authority.remember(self.accepted["content"], **opts)
                self.assertEqual(self.authority.inspect(row["id"])["status"], "active")
                self.assertIsNone(self.derive(row))

    def test_ambiguous_and_sensitive_sources_are_withheld(self):
        for text in (
            "Project: North. Project: South. Antenna routing failed.",
            "Project: North. Contact sample@example.invalid for antenna routing.",
        ):
            with self.subTest(size=len(text)):
                self.assertIsNone(self.derive(self.authority.remember(text, "fixture")))

    def test_changes_during_inference_withhold_hints(self):
        original = hints._infer_proposal
        for action in ("correct", "forget", "expire"):
            with self.subTest(action=action):
                row = self.authority.remember(self.accepted["content"], "fixture")

                def change(*args, row=row, action=action):
                    result = original(*args)
                    if action == "correct":
                        self.authority.correct(row["id"], row["content"], "fixture", 1)
                    elif action == "forget":
                        self.authority.forget(row["id"], 1)
                    else:
                        self.authority.set_retention(
                            row["id"], "2000-01-01T00:00:00Z", expected_revision=1
                        )
                    return result

                with patch.object(
                    hints, "_infer_proposal", side_effect=change
                ) as infer:
                    self.assertIsNone(self.derive(row))
                    infer.assert_called_once()
                self.assertEqual(
                    self.backend.documents[row["id"]]["_source"]["revision"], 2
                )

    def test_stale_search_cannot_resurrect_hints_after_correction_or_forget(self):
        old = self.derive(self.accepted)
        self.backend.stale = copy.deepcopy(list(self.backend.documents.values()))
        valid = hints.revalidate_ingestion_proposal
        self.assertTrue(valid(self.authority, old))
        self.assertFalse(valid(self.authority, replace(old, project="Other")))
        self.assertFalse(valid(self.authority, replace(old, revision=True)))
        fixed = self.authority.correct(
            old.record_id, "Project: Birch. Corrected antenna routing.", "fixture", 1
        )
        self.assertIsNone(self.derive(self.accepted))
        self.assertFalse(valid(self.authority, old))
        new = self.derive(fixed)
        self.assertEqual((new.project, new.revision), ("Birch", 2))
        self.assertTrue(valid(self.authority, new))
        self.authority.forget(new.record_id, 2)
        self.assertFalse(valid(self.authority, new))
