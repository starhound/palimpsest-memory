"""Adversarial checks for source-derived memory admission and lineage views."""

import base64
import json
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store


class KnowledgeAccessAdversarialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(
            Path(self.temp.name) / "memory.sqlite3", namespace="test", workspace="work"
        )
        self.service = Service(self.store)
        self.owner_credential = self.service.security.provision(
            "owner", "test", "work", "read-write", token="owner-adversarial-token"
        )
        self.reader_credential = self.service.security.provision(
            "reader", "test", "work", "agent", token="reader-adversarial-token"
        )
        self.owner = self.service.security.authenticate("owner-adversarial-token")
        self.reader = self.service.security.authenticate("reader-adversarial-token")
        self.source_id, self.memory_id = self.create_source_memory()

    def create_source_memory(self, content=b"Concealed source evidence phrase."):
        source = self.service.dispatch(
            "source_register",
            {"provider": "local", "label": "Private source"},
            principal=self.owner,
        )
        source_id = source["source_id"]
        self.service.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 0,
                "filename": "evidence.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(content).decode("ascii"),
            },
            principal=self.owner,
        )
        passage = self.service.dispatch(
            "source_search", {"query": "concealed evidence"}, principal=self.owner
        )["results"][0]
        proposal = self.service.dispatch(
            "source_memory_propose",
            {
                "statement": "The concealed source evidence phrase is durable.",
                "evidence": [{"chunk_id": passage["chunk_id"]}],
            },
            principal=self.owner,
        )
        approval = self.service.dispatch(
            "source_memory_review",
            {
                "proposal_id": proposal["proposal_id"],
                "decision": "approve",
                "evidence_hash": proposal["evidence_hash"],
            },
            principal=self.owner,
        )
        return source_id, approval["memory_id"]

    def test_belief_audit_filters_hidden_source_parents_and_successors(self):
        source_fact = self.store.inspect(self.memory_id, principal=self.owner)
        child = self.store.remember(
            "Ordinary child fact with no source disclosure.", source="user"
        )
        anchor = self.store.remember("Ordinary anchor fact.", source="user")
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET parent_id=? WHERE id=?",
                (self.memory_id, child["id"]),
            )
            db.execute(
                "UPDATE memories SET parent_id=? WHERE id=?",
                (anchor["id"], self.memory_id),
            )

        history = self.service.dispatch(
            "belief_audit", {"fact_id": child["id"]}, principal=self.reader
        )
        successors = self.service.dispatch(
            "belief_audit", {"fact_id": anchor["id"]}, principal=self.reader
        )
        self.assertNotIn(source_fact["content"], json.dumps(history))
        self.assertNotIn(self.memory_id, json.dumps(history))
        self.assertNotIn(source_fact["content"], json.dumps(successors))
        self.assertNotIn(self.memory_id, json.dumps(successors))

    def test_freshness_scan_hides_stale_source_rows_and_preference_writes_require_access(
        self,
    ):
        source_id, memory_id = self.source_id, self.memory_id
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET stale_status='unverifiable',memory_type='preference',preference_state='active' WHERE id=?",
                (memory_id,),
            )
        self.service.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 1,
                "filename": "evidence.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(b"Revised unrelated evidence.").decode(
                    "ascii"
                ),
            },
            principal=self.owner,
        )

        findings = self.store.freshness_scan(principal=self.owner)["findings"]
        self.assertNotIn(memory_id, [item["fact_id"] for item in findings])
        with self.store._connection() as db:
            stale_replay = self.store._redact_forgotten_result(
                db,
                {
                    "id": memory_id,
                    "content": "The concealed source evidence phrase is durable.",
                },
                principal=self.owner,
            )
        self.assertEqual(stale_replay, {"status": "unavailable"})
        self.service.dispatch(
            "source_disconnect", {"source_id": source_id}, principal=self.owner
        )
        with self.store.principal_scope(self.owner):
            with self.assertRaises(ValueError):
                self.store.update_preference(memory_id, "revoked")
            with self.assertRaises(ValueError):
                self.store.fact_trust(memory_id)
            with self.assertRaises(ValueError):
                self.service.research.get_uncertainty(memory_id)
            with self.store._connection() as db:
                replay = self.store._redact_forgotten_result(
                    db,
                    {
                        "id": memory_id,
                        "content": "The concealed source evidence phrase is durable.",
                    },
                    principal=self.owner,
                )
                affected_replay = self.store._redact_forgotten_result(
                    db, {"affected_ids": [memory_id]}, principal=self.owner
                )
            self.assertNotIn(
                "The concealed source evidence phrase is durable.", json.dumps(replay)
            )
            self.assertEqual(affected_replay["affected_ids"], [])

    def test_inspect_marks_source_revision_stale_then_denies_after_disconnect(self):
        source_id, memory_id = self.source_id, self.memory_id
        updated = self.service.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 1,
                "filename": "evidence.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(b"New current source revision.").decode(
                    "ascii"
                ),
            },
            principal=self.owner,
        )
        self.assertEqual(updated["generation"], 2)
        history = self.service.dispatch(
            "inspect", {"id": memory_id}, principal=self.owner
        )
        self.assertEqual(history["source_revision_state"], "stale")
        self.service.dispatch(
            "source_disconnect", {"source_id": source_id}, principal=self.owner
        )
        with self.assertRaises(ValueError):
            self.service.dispatch("inspect", {"id": memory_id}, principal=self.owner)
        self.assertEqual(self.store.search("concealed source evidence"), [])

    def test_service_principal_scope_does_not_leak_between_requests(self):
        owner_results = self.service.dispatch(
            "search",
            {"query": "concealed source evidence durable"},
            principal=self.owner,
        )["results"]
        reader_results = self.service.dispatch(
            "search",
            {"query": "concealed source evidence durable"},
            principal=self.reader,
        )["results"]
        owner_results_again = self.service.dispatch(
            "search",
            {"query": "concealed source evidence durable"},
            principal=self.owner,
        )["results"]
        self.assertIn(self.memory_id, [item["id"] for item in owner_results])
        self.assertNotIn(self.memory_id, [item["id"] for item in reader_results])
        self.assertIn(self.memory_id, [item["id"] for item in owner_results_again])

    def test_entity_conflict_research_graph_and_bsc_paths_keep_source_gate(self):
        anchor = self.store.remember("Visible graph anchor fact.", source="user")
        with self.store.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO entities(name) VALUES(?)",
                ("hidden-source-entity",),
            )
            db.execute(
                "INSERT OR IGNORE INTO memory_entities(memory_id,entity_name) VALUES(?,?)",
                (self.memory_id, "hidden-source-entity"),
            )
            db.execute(
                "INSERT INTO graph_edges(src,dst,kind,weight) VALUES(?,?,?,?)",
                (anchor["id"], self.memory_id, "test-link", 1.0),
            )
        with self.store.principal_scope(self.reader):
            self.assertEqual(self.store.entity_facts("hidden-source-entity"), [])
            walk = self.service.research.graph_walk(anchor["id"], depth=2)
            self.assertEqual(walk, [anchor["id"]])
        with self.assertRaises(ValueError):
            self.store.conflict_explain(
                self.memory_id, anchor["id"], principal=self.reader
            )
        with self.assertRaises(ValueError):
            self.store.bsc_rebuild([self.memory_id], principal=self.reader)

    def test_source_facts_cannot_be_copied_into_unlinked_corrections_or_gists(self):
        with self.assertRaisesRegex(ValueError, "source-derived"):
            self.store.correct(
                self.memory_id,
                "The concealed source evidence phrase was rewritten.",
                "user-correction",
                principal=self.owner,
            )
        with self.assertRaisesRegex(ValueError, "source-derived"):
            self.service.research.consolidate([self.memory_id], principal=self.owner)

    def test_forget_does_not_cascade_through_a_hidden_source_parent(self):
        child = self.store.remember(
            "Visible child attached to a hidden source parent.", source="user"
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET parent_id=? WHERE id=?",
                (self.memory_id, child["id"]),
            )
        with self.assertRaisesRegex(ValueError, "memory not available"):
            self.store.forget(child["id"], principal=self.reader)
        with self.store._connection() as db:
            statuses = dict(
                db.execute(
                    "SELECT id,status FROM memories WHERE id IN (?,?)",
                    (self.memory_id, child["id"]),
                ).fetchall()
            )
        self.assertEqual(statuses[self.memory_id], "active")
        self.assertEqual(statuses[child["id"]], "active")


if __name__ == "__main__":
    unittest.main()
