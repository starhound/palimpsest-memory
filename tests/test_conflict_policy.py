import unittest

from tests import test_authority_conflicts as fixtures
from tests.retention_fixtures import remember_verified


class ConflictPolicyTests(unittest.TestCase):
    setUp = fixtures.AuthorityConflictTests.setUp
    args = fixtures.AuthorityConflictTests.args
    resolve = fixtures.AuthorityConflictTests.resolve
    review = fixtures.AuthorityConflictTests.review
    history = fixtures.AuthorityConflictTests.history

    def test_review_queue_does_not_leak_private_or_permanently_excluded_claims(self):
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private',owner_agent='owner',owner_deployment='other' WHERE id=?", (self.right["id"],))
        self.assertEqual(self.service.dispatch("conflict_review", {}, principal=self.actor), [])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='global',category='secret' WHERE id=?", (self.right["id"],))
        self.assertEqual(self.service.dispatch("conflict_review", {}, principal=self.actor), [])

    def test_authenticated_read_only_and_wrong_workspace_roles_cannot_resolve(self):
        from palimpsest.security import RoleError
        for agent, workspace, role in (("reader", "w", "agent"), ("outsider", "other", "read-write")):
            record = self.service.security.provision(agent, "deploy", workspace, role=role)
            principal = self.service.security.authenticate(record["token"])
            with self.assertRaises(RoleError):
                self.service.dispatch("conflict_resolve", self.args(), principal=principal)
        self.assertEqual(self.history()["event_count"], 0)

    def test_resolution_preserves_non_conflict_state_and_historical_exclusions(self):
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (self.left["id"], "2999-01-01T00:00:00Z", "explicit"))
        before = [self.store.inspect(row["id"]) for row in (self.left, self.right)]
        self.resolve()
        after = [self.store.inspect(row["id"]) for row in (self.left, self.right)]
        # Eligibility changes must invalidate vector snapshots, not lifecycle data.
        for old, new in zip(before, after):
            self.assertNotEqual(old["vector_revision"], new["vector_revision"])
        def unchanged(row):
            return {k:v for k,v in row.items() if k not in {"conflict_status", "conflict_group", "history", "vector_revision"}}
        self.assertEqual([unchanged(row) for row in before], [unchanged(row) for row in after])
        with self.store._connection() as db:
            self.assertEqual(tuple(db.execute("SELECT expires_at,policy FROM retention WHERE fact_id=?", (self.left["id"],)).fetchone()), ("2999-01-01T00:00:00Z", "explicit"))
        for op in ("search", "search_hybrid", "embedding_search"):
            response = self.service.dispatch(op, {"query":"Cedar retention window", "as_of":"2026-01-03T00:00:00Z"}, principal=self.actor)
            self.assertEqual([r["id"] for r in response["results"]], [self.left["id"]])

    def test_partial_conflict_group_cannot_be_resolved(self):
        third = remember_verified(self.store, "Cedar retention window is 90 days", "policy:cedar")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET conflict_status='unresolved',conflict_group='three-claims' WHERE id IN (?,?,?)", (self.left["id"], self.right["id"], third["id"]))
        with self.assertRaisesRegex(ValueError, "complete conflict group"):
            self.resolve()
        self.assertEqual(self.history()["event_count"], 0)
