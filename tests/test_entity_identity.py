"""Issue #218 explicit, scope-bound entity identity links."""
import os
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.entity_identity import LINKS
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


def remember_fixture(store, content, entities):
    row = store.remember(content, source="evaluation:entity-identity", entities=entities)
    store.provenance_repair(row["id"], source_ref="tests/test_entity_identity.py",
                            user_confirmed=True)
    return row


class EntityIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.db"
        self.env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Store(self.path, namespace="eval", workspace="w")
        self.service = Service(self.store)

    def source_pair(self):
        subject = remember_fixture(
            self.store, "Vega station owner is Mira", ["Vega", "Mira"])
        related = remember_fixture(
            self.store, "Mira Chen belongs to Platform team", ["Mira Chen", "Platform"])
        return subject, related

    def identity_objects(self):
        with closing(sqlite3.connect(self.path)) as db:
            return sorted(row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'research_schema_entity_identity_%'"))

    def test_preview_is_read_only_and_linked_reviewed_alias_returns_distinct_provenance(self):
        subject, related = self.source_pair()
        before_objects = self.identity_objects()
        before_audit = self.store.audit_verify().get('event_count')
        mentions = [
            {"memory_id": subject["id"], "entity_name": "Mira"},
            {"memory_id": related["id"], "entity_name": "Mira Chen"},
        ]
        preview = self.service.dispatch("entity_identity_preview", {"mentions": mentions})
        self.assertEqual(before_objects, self.identity_objects())
        self.assertEqual(before_audit, self.store.audit_verify().get('event_count'))
        self.assertEqual(preview["policy"], "explicit_source_identity_not_entailment")
        preview_mentions = {(item["memory_id"], item["entity_name"])
                            for item in preview["mentions"]}
        self.assertEqual(preview_mentions, {
            (subject["id"], "Mira"), (related["id"], "Mira Chen")})

        linked = self.service.dispatch("entity_identity_link", {
            "mentions": mentions,
            "canonical_entity_id": preview["canonical_entity_id"],
            "review_hash": preview["review_hash"],
            "confirmed": True,
            "request_id": "identity-link-request-001",
        })
        replay = self.service.dispatch("entity_identity_link", {
            "mentions": mentions,
            "canonical_entity_id": preview["canonical_entity_id"],
            "review_hash": preview["review_hash"],
            "confirmed": True,
            "request_id": "identity-link-request-001",
        })
        self.assertEqual(linked, replay)
        self.assertEqual(linked["state"], "linked")
        self.assertEqual(linked["linked_mentions"], 2)
        self.assertTrue(self.identity_objects())

        query = "Who owns the Vega station and which team is Mira in?"
        rows = self.store.search(query, limit=8, resolve=False)
        target = next(row for row in rows if row["id"] == related["id"])
        provenance = target["identity_provenance"]
        self.assertEqual(provenance[0]["kind"], "reviewed_identity")
        self.assertEqual(provenance[0]["canonical_entity_id"], preview["canonical_entity_id"])
        self.assertEqual(provenance[0]["review_hash"], preview["review_hash"])

    def test_equal_names_remain_lexical_only_and_review_hash_changes_refuse(self):
        left = remember_fixture(self.store, "Aster host runs worker", ["Aster", "Mira"])
        right = remember_fixture(self.store, "Mira manages worker team", ["Mira", "Team"])
        rows = self.store.search("Who manages the Aster host worker?", resolve=False)
        for row in rows:
            for item in row.get("identity_provenance", []):
                self.assertEqual(item["kind"], "lexical_bridge")
        mentions = [
            {"memory_id": left["id"], "entity_name": "Mira"},
            {"memory_id": right["id"], "entity_name": "Mira"},
        ]
        preview = self.service.dispatch("entity_identity_preview", {"mentions": mentions})
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET content=? WHERE id=?",
                       ("Mira manages worker team changed", right["id"]))
        before = self.identity_objects()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.service.dispatch("entity_identity_link", {
                "mentions": mentions,
                "canonical_entity_id": preview["canonical_entity_id"],
                "review_hash": preview["review_hash"],
                "confirmed": True,
                "request_id": "identity-link-request-002",
            })
        self.assertEqual(before, self.identity_objects())

    def test_changed_source_or_target_content_suppresses_reviewed_identity(self):
        for changed_id in ("source", "target"):
            with self.subTest(changed_endpoint=changed_id):
                subject, related = self.source_pair()
                mentions = [
                    {"memory_id": subject["id"], "entity_name": "Mira"},
                    {"memory_id": related["id"], "entity_name": "Mira Chen"},
                ]
                preview = self.service.dispatch("entity_identity_preview", {"mentions": mentions})
                self.service.dispatch("entity_identity_link", {
                    "mentions": mentions,
                    "canonical_entity_id": preview["canonical_entity_id"],
                    "review_hash": preview["review_hash"],
                    "confirmed": True,
                    "request_id": f"identity-hash-link-{changed_id}-001",
                })
                row_id = subject["id"] if changed_id == "source" else related["id"]
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE memories SET content=content || ' revised' WHERE id=?",
                               (row_id,))
                rows = self.store.search(
                    "Who owns the Vega station and which team is Mira in?", resolve=False)
                target = next((row for row in rows if row["id"] == related["id"]), None)
                self.assertFalse(target and any(
                    item.get("kind") == "reviewed_identity"
                    for item in target.get("identity_provenance", [])))

    def test_private_endpoint_refuses_foreign_principal_without_presence_leak(self):
        subject, related = self.source_pair()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private',owner_agent='other',"
                       "owner_deployment='d' WHERE id=?", (related["id"],))
        mentions = [
            {"memory_id": subject["id"], "entity_name": "Mira"},
            {"memory_id": related["id"], "entity_name": "Mira Chen"},
        ]
        with self.assertRaisesRegex(ValueError, "unavailable or stale"):
            self.service.dispatch("entity_identity_preview", {
                "mentions": mentions}, principal=Identity("caller", "d", "w"))

    def test_revocation_is_audited_idempotent_and_stops_reviewed_propagation(self):
        subject, related = self.source_pair()
        mentions = [
            {"memory_id": subject["id"], "entity_name": "Mira"},
            {"memory_id": related["id"], "entity_name": "Mira Chen"},
        ]
        preview = self.service.dispatch("entity_identity_preview", {"mentions": mentions})
        linked = self.service.dispatch("entity_identity_link", {
            "mentions": mentions,
            "canonical_entity_id": preview["canonical_entity_id"],
            "review_hash": preview["review_hash"],
            "confirmed": True,
            "request_id": "identity-link-request-003",
        })
        link_id = linked["link_ids"][0]
        args = {"link_id": link_id, "reason": "review withdrew identity decision",
                "confirmed": True, "request_id": "identity-revoke-request-01"}
        first = self.service.dispatch("entity_identity_revoke", args)
        replay = self.service.dispatch("entity_identity_revoke", args)
        self.assertEqual(first, replay)
        self.assertEqual(first["state"], "revoked")
        query = "Who owns the Vega station and which team is Mira in?"
        rows = self.store.search(query, limit=8, resolve=False)
        self.assertNotIn(related["id"], {row["id"] for row in rows})

    def test_link_and_service_audit_commit_atomically(self):
        subject, related = self.source_pair()
        mentions = [
            {"memory_id": subject["id"], "entity_name": "Mira"},
            {"memory_id": related["id"], "entity_name": "Mira Chen"},
        ]
        preview = self.service.dispatch("entity_identity_preview", {"mentions": mentions})
        before = self.identity_objects()
        with patch.object(self.service, "_audit", side_effect=RuntimeError("audit failure")):
            with self.assertRaisesRegex(RuntimeError, "audit failure"):
                self.service.dispatch("entity_identity_link", {
                    "mentions": mentions,
                    "canonical_entity_id": preview["canonical_entity_id"],
                    "review_hash": preview["review_hash"],
                    "confirmed": True,
                    "request_id": "identity-link-request-004",
                })
        self.assertEqual(before, self.identity_objects())
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM requests WHERE request_id='identity-link-request-004'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='entity_identity_link'").fetchone()[0], 0)

    def test_older_reader_policy_rejects_versioned_identity_extension(self):
        subject, related = self.source_pair()
        mentions = [
            {"memory_id": subject["id"], "entity_name": "Mira"},
            {"memory_id": related["id"], "entity_name": "Mira Chen"},
        ]
        preview = self.service.dispatch("entity_identity_preview", {"mentions": mentions})
        self.service.dispatch("entity_identity_link", {
            "mentions": mentions,
            "canonical_entity_id": preview["canonical_entity_id"],
            "review_hash": preview["review_hash"],
            "confirmed": True,
            "request_id": "identity-link-request-005",
        })
        from palimpsest import extension_migrations
        with self.store._connection() as db:
            db.execute("BEGIN")
            with patch.object(extension_migrations, "OPTIONAL_SCHEMA_OBJECTS", {}):
                with self.assertRaises(extension_migrations.ExtensionCompatibilityError):
                    extension_migrations.validate(db)


if __name__ == "__main__":
    unittest.main()
