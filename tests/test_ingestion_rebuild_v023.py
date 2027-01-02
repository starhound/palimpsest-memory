"""Bounded exact-ID rebuilds of pending ingestion topic proposals."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service

from palimpsest.domains.cognition import ingestion_topics
from palimpsest.store import Store


class IngestionProposalRebuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(
            Path(self.temp.name) / "rebuild.sqlite3", "synthetic", "desk"
        )

    def rebuild(self, source_ids, **kwargs):
        rebuild = getattr(ingestion_topics, "rebuild_ingestion_topic_proposals", None)
        self.assertTrue(callable(rebuild), "bounded exact-ID rebuild helper is missing")
        return rebuild(self.store, source_ids, **kwargs)

    def remember(self, name, *, content=None, **kwargs):
        content = content or (
            f"Project: {name}. Receiver telemetry tracks relay timing, "
            "antenna alignment, and recovery operations."
        )
        return self.store.remember(content, "synthetic:" + name.casefold(), **kwargs)

    def test_rebuild_is_opt_in_exact_id_and_pending_only(self):
        first = self.remember("Cedar Harbor")
        second = self.remember("Ridge Beacon")

        with patch.object(
            self.store, "search", side_effect=AssertionError("rebuild must not search")
        ):
            self.assertEqual(self.rebuild([first["id"]]), ())
            proposals = self.rebuild([second["id"]], enabled=True)

        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0].record_id, second["id"])
        self.assertEqual(proposals[0].source, second["source"])
        self.assertEqual(proposals[0].revision, 1)
        self.assertEqual(proposals[0].status, "pending")
        self.assertFalse(proposals[0].recallable)
        self.assertNotIn("content", proposals[0].as_dict())

    def test_malformed_unbounded_and_oversized_batches_fail_before_store_io(self):
        batches = (
            "not-an-id-sequence",
            (item for item in ("unbounded",)),
            [],
            [""],
            ["source:duplicate", "source:duplicate"],
            [None],
            ["x" * 257],
            ["é" * 129],
            ["\ud800"],
            [" "],
            [f"source:{index}" for index in range(33)],
        )
        with patch.object(
            self.store,
            "read_session",
            side_effect=AssertionError("invalid batches must fail before I/O"),
        ) as read_session:
            for batch in batches:
                with self.subTest(batch_type=type(batch).__name__):
                    with self.assertRaises(ValueError):
                        self.rebuild(batch, enabled=True)
        read_session.assert_not_called()

    def test_fresh_exact_reads_withhold_stale_handles_and_ineligible_sources(self):
        live = self.remember("Cedar Harbor")
        corrected = self.remember("Ridge Beacon")
        expired = self.remember("Amber Channel")
        forgotten = self.remember("Moss Station")
        ambiguous = self.remember(
            "Ambiguous",
            content=(
                "Project: Rose Cove. Project: Moon Reach. Receiver diagnostics track "
                "telemetry, relay timing, and recovery operations."
            ),
        )
        secret = self.remember("Secret Harbor", category="secret")
        stale_index_ids = [
            live["id"],
            corrected["id"],
            expired["id"],
            forgotten["id"],
            ambiguous["id"],
            secret["id"],
            "missing:source-id",
        ]

        self.store.provenance_repair(corrected["id"], user_confirmed=True)
        self.store.correct(
            corrected["id"],
            "Project: Ridge Beacon. Corrected receiver telemetry tracks relay "
            "timing, antenna alignment, and recovery operations.",
            "synthetic:correction",
        )
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO retention(fact_id, expires_at, policy) VALUES(?, ?, ?)",
                (expired["id"], "2000-01-01", "synthetic-test-expiration"),
            )
        self.store.forget(forgotten["id"])

        stale_index_hits = [{"id": record_id} for record_id in stale_index_ids]
        with patch.object(
            self.store, "search", return_value=stale_index_hits
        ) as stale_search:
            stale_index_ids = [
                hit["id"] for hit in self.store.search("synthetic stale-index control")
            ]
            proposals = self.rebuild(stale_index_ids, enabled=True)
        stale_search.assert_called_once_with("synthetic stale-index control")
        self.assertEqual(
            [item.record_id for item in proposals],
            [live["id"]],
            msg=repr([(item.record_id, item.project) for item in proposals]),
        )

    def test_rebuild_requires_a_fresh_reader_and_drops_uncommitted_sources(self):
        live = self.remember("Cedar Harbor")
        with self.store.read_session():
            self.assertEqual(self.rebuild([live["id"]], enabled=True), ())
        self.assertEqual(
            [item.record_id for item in self.rebuild([live["id"]], enabled=True)],
            [live["id"]],
        )

        with self.store.transaction():
            uncommitted = self.remember("Willow Dock")
            self.assertEqual(self.rebuild([uncommitted["id"]], enabled=True), ())
        self.assertEqual(
            [
                item.record_id
                for item in self.rebuild([uncommitted["id"]], enabled=True)
            ],
            [uncommitted["id"]],
        )

    def test_protected_store_and_wrong_principal_return_no_proposals(self):
        row = self.remember("Cedar Harbor")
        self.store._protected_review = True
        self.assertEqual(self.rebuild([row["id"]], enabled=True), ())
        self.store._protected_review = False

        service = Service(self.store, require_principal=True)
        owner_grant = service.security.provision("owner", "test", "desk", "agent")
        other_grant = service.security.provision("other", "test", "desk", "agent")
        owner = service.security.authenticate(owner_grant["token"], workspace="desk")
        other = service.security.authenticate(other_grant["token"], workspace="desk")
        private = self.remember(
            "Private Harbor",
            visibility="private",
            owner_agent=owner.agent,
            owner_deployment=owner.deployment,
        )
        self.assertEqual(
            self.rebuild([private["id"]], enabled=True, principal=other), ()
        )
        self.assertEqual(
            [
                item.record_id
                for item in self.rebuild([private["id"]], enabled=True, principal=owner)
            ],
            [private["id"]],
        )

    def test_common_final_check_drops_a_proposal_corrected_during_later_work(self):
        first = self.remember("Cedar Harbor")
        second = self.remember("Ridge Beacon")
        original_topics = ingestion_topics._topics
        calls = 0

        def correct_first_during_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.store.provenance_repair(first["id"], user_confirmed=True)
                self.store.correct(
                    first["id"],
                    "Project: Cedar Harbor. Corrected receiver telemetry tracks "
                    "relay timing, antenna alignment, and recovery operations.",
                    "synthetic:mid-batch-correction",
                )
            return original_topics(*args)

        with patch.object(
            ingestion_topics, "_topics", side_effect=correct_first_during_second
        ):
            proposals = self.rebuild([first["id"], second["id"]], enabled=True)
        self.assertEqual([item.record_id for item in proposals], [second["id"]])

    def test_common_final_check_drops_prior_proposal_after_credential_revocation(self):
        service = Service(self.store, require_principal=True)
        owner_grant = service.security.provision("owner", "test", "desk", "agent")
        admin_grant = service.security.provision("admin", "test", "desk", "admin")
        owner = service.security.authenticate(owner_grant["token"], workspace="desk")
        admin = service.security.authenticate(admin_grant["token"], workspace="desk")
        first = self.remember(
            "Cedar Harbor",
            visibility="private",
            owner_agent=owner.agent,
            owner_deployment=owner.deployment,
        )
        second = self.remember(
            "Ridge Beacon",
            visibility="private",
            owner_agent=owner.agent,
            owner_deployment=owner.deployment,
        )
        ids = [first["id"], second["id"]]
        original_topics = ingestion_topics._topics
        # Count inference on an unchanged batch first. Revoke on the last
        # inference even if a future implementation adds another pass.
        with patch.object(
            ingestion_topics, "_topics", wraps=original_topics
        ) as control:
            self.assertEqual(len(self.rebuild(ids, enabled=True, principal=owner)), 2)
        self.assertGreaterEqual(control.call_count, 2)
        calls = 0

        def revoke_during_last_inference(*args):
            nonlocal calls
            calls += 1
            if calls == control.call_count:
                service.security.revoke(owner.credential_id, actor=admin)
            return original_topics(*args)

        with patch.object(
            ingestion_topics, "_topics", side_effect=revoke_during_last_inference
        ):
            proposals = self.rebuild(ids, enabled=True, principal=owner)
        self.assertEqual(calls, control.call_count)
        self.assertEqual(proposals, ())

    def test_snapshot_cost_is_constant_and_inference_runs_once_per_source(self):
        rows = [self.remember(f"Relay {index}") for index in range(32)]
        ids = [row["id"] for row in rows]
        with (
            patch.object(
                self.store, "read_session", wraps=self.store.read_session
            ) as sessions,
            patch.object(
                ingestion_topics, "_topics", wraps=ingestion_topics._topics
            ) as infer,
        ):
            proposals = self.rebuild(ids, enabled=True)
        self.assertEqual([p.record_id for p in proposals], ids)
        self.assertEqual(sessions.call_count, 2)
        self.assertEqual(infer.call_count, len(ids))


if __name__ == "__main__":
    unittest.main()
