"""Release 160: correction successors must carry provenance bound to the NEW content.

Observed on origin/master (PR #164 body): Store.correct -> _insert leaves the
successor at the schema default provenance_status='legacy', so after bd6d96a
every correction successor (manual Store.correct and explicit
correction_request alike) is refused by retrieval, cannot be corrected again,
and has no provenance_hash to revalidate against.

Acceptance contract asserted here (RED until the Store owner binds provenance
in Store.correct; see docs/correction-provenance-binding.md):
  * successor is retrieval-eligible without any fixture repair;
  * successor provenance_hash == sha256(new content) == event new_content_sha256,
    never the parent's evidence hash (no blind inheritance of old evidence);
  * successor provenance_ref names the correction event, provenance_version
    names the lineage policy;
  * stale_revalidate on the successor accepts the new-content hash and rejects
    the parent's hash;
  * chained corrections stay eligible; explicit correction_request successors
    carry actor/request/source_ref provenance and replay idempotently.

Invariants that must stay GREEN before and after the fix:
  * a legacy (unrepaired) parent is still not eligible for correction;
  * correction idempotency, superseded-parent classification, as-of history;
  * foreign workspace scope can neither correct nor see the successor.

Repro (synthetic SQLite, telemetry off):
  PYTHONPATH=$PWD .venv/bin/python -m unittest tests.test_correction_provenance_binding -v
"""
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.retrieval import provenance_decision, support_decision
from palimpsest.service import Service
from palimpsest.store import Store

PROVENANCE_FIELDS = ("provenance_status", "provenance_complete", "provenance_ref",
                     "provenance_hash", "provenance_version", "stale_status")


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


@contextmanager
def inject_correction_event_failure(store, message):
    """Connection-local fault: the correction_events insert aborts.

    The TEMP trigger lives only on the write connection that creates it, so
    the persisted schema is untouched and the fault dies with the connection.
    """
    original = store._connection

    @contextmanager
    def faulted(write=False):
        with original(write=write) as db:
            if write:
                db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS synthetic_correction_event_failure
                    BEFORE INSERT ON correction_events
                    BEGIN SELECT RAISE(ABORT, '{message}'); END""")
            yield db

    with patch.object(store, "_connection", faulted):
        yield


class CorrectionProvenanceBindingTests(unittest.TestCase):
    OLD = "Project timeout is 30 seconds"
    NEW = "Project timeout is 45 seconds"
    THIRD = "Project timeout is 60 seconds"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "synthetic.db"
        self.store = Store(self.path, namespace="n", workspace="w")
        self.principal = Identity("reviewer", "deploy", "w")
        self.parent = self.store.remember(self.OLD, "user", t_valid="2026-01-01T00:00:00Z")
        self.parent_hash = sha256(self.OLD)
        # Real parent admission with explicit evidence (no successor repair anywhere).
        repaired = self.store.provenance_repair(
            self.parent["id"], source_ref="evidence:timeout#1", source_hash=self.parent_hash,
            source_version="evidence-v1", user_confirmed=True)
        self.assertTrue(repaired["repair_applied"])
        self.assertEqual(repaired["classification"], "verified")

    def correct(self, target_id, content, t_valid, request_id):
        return self.store.correct(target_id, content, "user-confirmation:turn-9", t_valid=t_valid,
                                  principal=self.principal, request_id=request_id)

    def provenance(self, ident, principal=None):
        row = self.store.inspect(ident, principal=principal)
        return row, {k: row.get(k) for k in PROVENANCE_FIELDS}

    def ids(self, query, **kwargs):
        return [r["id"] for r in self.store.search(query, **kwargs)]

    # ---- product gap: RED on origin/master -------------------------------

    def test_manual_correction_successor_is_retrieval_eligible_without_fixture_repair(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        row, prov = self.provenance(succ["id"])
        self.assertEqual(row["status"], "active")
        self.assertEqual(provenance_decision(row).rejection_reasons, (), prov)
        self.assertTrue(support_decision(row, threshold=self.store.support_threshold).supported, prov)
        inspected = self.store.provenance_inspect(succ["id"])
        self.assertEqual(inspected["classification"], "verified", inspected)
        self.assertTrue(inspected["eligible"])
        # Current read returns the correction; historical reads stay bitemporal.
        self.assertEqual(self.ids("Project timeout"), [succ["id"]])
        self.assertEqual(self.ids("Project timeout", as_of="2026-01-05T00:00:00Z"), [self.parent["id"]])
        self.assertEqual(self.ids("Project timeout", as_of="2026-01-11T00:00:00Z"), [succ["id"]])

    def test_successor_source_hash_binds_to_new_content_not_parent_evidence(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        event = self.store.correction_history(self.parent["id"], principal=self.principal)["events"][0]
        new_hash = sha256(self.NEW)
        self.assertEqual(event["new_content_sha256"], new_hash)
        self.assertEqual(event["old_content_sha256"], self.parent_hash)
        row, prov = self.provenance(succ["id"])
        self.assertEqual(prov["provenance_hash"], new_hash, prov)
        self.assertNotEqual(prov["provenance_hash"], self.parent_hash, "successor must not inherit parent evidence hash")
        self.assertIn(prov["provenance_status"], {"verified", "imported"}, prov)
        self.assertIn(event["event_id"], prov["provenance_ref"] or "", prov)
        self.assertEqual(prov["provenance_version"], event["policy_version"], prov)
        # Parent evidence is left untouched by the correction.
        _, parent_prov = self.provenance(self.parent["id"])
        self.assertEqual(parent_prov["provenance_hash"], self.parent_hash)
        self.assertEqual(parent_prov["provenance_ref"], "evidence:timeout#1")
        self.assertEqual(parent_prov["provenance_version"], "evidence-v1")

    def test_successor_stale_revalidation_accepts_new_evidence_and_rejects_parent_evidence(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        fresh = self.store.stale_revalidate(succ["id"], source_hash=sha256(self.NEW), request_id="reval-new")
        self.assertEqual(fresh["outcome"], "revalidated", fresh)
        self.assertTrue(fresh["eligible"])
        stale = self.store.stale_revalidate(succ["id"], source_hash=self.parent_hash, request_id="reval-old")
        self.assertEqual(stale["outcome"], "superseded", stale)
        self.assertFalse(stale["eligible"])

    def test_chained_corrections_remain_eligible(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        third = self.correct(succ["id"], self.THIRD, "2026-01-20T00:00:00Z", "correction-2")
        self.assertEqual(third["parent_id"], succ["id"])
        row, prov = self.provenance(third["id"])
        self.assertEqual(provenance_decision(row).rejection_reasons, (), prov)
        self.assertEqual(prov["provenance_hash"], sha256(self.THIRD), prov)
        history = self.store.correction_history(self.parent["id"], principal=self.principal)
        self.assertEqual([e["new_fact_id"] for e in history["events"]], [succ["id"], third["id"]])
        self.assertEqual(self.ids("Project timeout"), [third["id"]])
        self.assertEqual(self.ids("Project timeout", as_of="2026-01-15T00:00:00Z"), [succ["id"]])
        self.assertEqual(self.store.provenance_inspect(succ["id"])["classification"], "superseded")

    def test_explicit_correction_successor_carries_actor_event_and_consent_provenance(self):
        svc = Service(self.store, require_principal=True)
        owner = Identity("owner", "deploy", "w")
        parent = svc.dispatch("remember", dict(content="synthetic tea", source="manual", visibility="private"), principal=owner)
        admitted = self.store.provenance_repair(parent["id"], source_ref="evidence:tea#1", source_hash=sha256("synthetic tea"),
                                                source_version="evidence-v1", user_confirmed=True, principal=owner)
        self.assertEqual(admitted["classification"], "verified")
        receipt = svc.dispatch("ingest_turn", dict(conversation_id="c", session_id="s", turn_id="t",
                                                   content='correct memory "synthetic tea" to "synthetic coffee"'), principal=owner)
        args = dict(source_turn_id=receipt["source_turn_id"])
        preview = svc.dispatch("correction_request", args, principal=owner)
        self.assertEqual(preview["status"], "review_required", preview)
        confirm = dict(args, target_id=preview["target_id"], review_hash=preview["review_hash"],
                       confirmed=True, request_id="apply-key")
        result = svc.dispatch("correction_request", confirm, principal=owner)
        self.assertEqual(result["status"], "corrected", result)
        memory = result["memory"]
        row, prov = self.provenance(memory["id"], principal=owner)
        self.assertEqual(provenance_decision(row).rejection_reasons, (), prov)
        self.assertEqual(prov["provenance_hash"], sha256("synthetic coffee"), prov)
        self.assertNotEqual(prov["provenance_hash"], sha256("synthetic tea"))
        event = self.store.correction_history(parent["id"], principal=owner)["events"][0]
        self.assertEqual(event["new_fact_id"], memory["id"])
        self.assertEqual(event["actor"], "owner:deploy")
        self.assertEqual(event["request_id"], "apply-key")
        self.assertEqual(event["source_ref"], "turn:" + receipt["source_turn_id"])
        self.assertEqual(event["new_content_sha256"], prov["provenance_hash"])
        self.assertIn(event["event_id"], prov["provenance_ref"] or "", prov)
        self.assertEqual([r["id"] for r in self.store.search("synthetic coffee", principal=owner)], [memory["id"]])
        # Replay of the confirmed request is idempotent and writes nothing new.
        self.assertEqual(svc.dispatch("correction_request", confirm, principal=owner), result)
        self.assertEqual(self.store.correction_history(parent["id"], principal=owner)["event_count"], 1)

    # ---- invariants that must hold before and after the fix ---------------

    def test_idempotent_replay_returns_bound_provenance_from_cached_result(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        replay = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        bound = {k: succ.get(k) for k in PROVENANCE_FIELDS[:5]}
        self.assertEqual(bound["provenance_status"], "verified", bound)
        self.assertEqual(bound["provenance_hash"], sha256(self.NEW), bound)
        self.assertEqual(bound["provenance_ref"], "correction-event:" + succ["correction_event_id"], bound)
        self.assertEqual(bound["provenance_version"], "correction-lineage-v1", bound)
        # The idempotent cache carries the same binding the row persists.
        self.assertEqual({k: replay.get(k) for k in PROVENANCE_FIELDS[:5]}, bound)
        _, persisted = self.provenance(succ["id"])
        self.assertEqual({k: persisted[k] for k in PROVENANCE_FIELDS[:5]}, bound)
        # Replay never re-binds or re-writes: still a single row and event.
        self.assertEqual(sum(1 for r in self.store.list_facts() if r.get("parent_id") == self.parent["id"]), 1)
        self.assertEqual(self.store.correction_history(self.parent["id"])["event_count"], 1)

    def test_failed_correction_rolls_back_successor_binding_and_parent_state(self):
        _, parent_before = self.provenance(self.parent["id"])
        with inject_correction_event_failure(self.store, "synthetic event failure"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic event failure"):
                self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        # No successor row survives (bound or legacy), the parent is still the
        # active leaf with its own evidence, and no event or cached result exists.
        self.assertEqual([r["id"] for r in self.store.list_facts() if r.get("parent_id")], [])
        parent_row, parent_after = self.provenance(self.parent["id"])
        self.assertEqual(parent_row["status"], "active")
        self.assertIsNone(parent_row.get("superseded_by"))
        self.assertEqual(parent_after, parent_before)
        self.assertEqual(self.store.correction_history(self.parent["id"])["event_count"], 0)
        self.assertEqual(self.ids("Project timeout"), [self.parent["id"]])
        # The fault died with its connection: the same request now applies and
        # binds the successor (the aborted attempt left no idempotency record).
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        self.assertEqual(succ["provenance_hash"], sha256(self.NEW))
        self.assertEqual(self.ids("Project timeout"), [succ["id"]])

    def test_binding_does_not_upgrade_ordinary_remember_or_parent_evidence(self):
        sibling = self.store.remember("Unrelated legacy row", "user", t_valid="2026-01-01T00:00:00Z")
        self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        _, sibling_prov = self.provenance(sibling["id"])
        self.assertEqual(sibling_prov["provenance_status"], "legacy", sibling_prov)
        self.assertIsNone(sibling_prov["provenance_hash"])
        self.assertEqual(provenance_decision(self.store.inspect(sibling["id"])).rejection_reasons, ("provenance_legacy",))
        _, parent_prov = self.provenance(self.parent["id"])
        self.assertEqual((parent_prov["provenance_ref"], parent_prov["provenance_hash"], parent_prov["provenance_version"]),
                         ("evidence:timeout#1", self.parent_hash, "evidence-v1"))

    def test_binding_creates_no_vector_cleanup_obligation_for_unmaterialized_successor(self):
        """Regression (release 160 full suite): binding provenance by UPDATE after
        _insert fired vector_source_update, which enqueued an unknown-target
        cleanup job for a successor that was never written to any vector
        backend. No backend can acknowledge an unknown target, so
        forget_cleanup_process stayed retry_pending forever for the workspace
        (tests.test_cascade_forget chain(), tests.test_vector_invalidation).
        The successor must be bound in its INSERT and owe nothing."""
        # setUp's parent repair is itself a provenance UPDATE of a persisted row
        # and legitimately owes cleanup; only the parent may ever be queued.
        self.assertEqual({j["fact_id"] for j in self.store.forget_cleanup_jobs()}, {self.parent["id"]})
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        with self.store._connection() as db:
            jobs = [dict(r) for r in db.execute("SELECT fact_id,status,unknown_target FROM forget_cleanup_jobs")]
        self.assertEqual([j for j in jobs if j["fact_id"] == succ["id"]], [], jobs)
        self.assertEqual([j["fact_id"] for j in jobs], [self.parent["id"]], jobs)
        _, prov = self.provenance(succ["id"])
        self.assertEqual(prov["provenance_status"], "verified", prov)
        self.assertEqual(prov["provenance_hash"], sha256(self.NEW))
        self.assertEqual(prov["provenance_ref"], "correction-event:" + succ["correction_event_id"])
        self.assertEqual(prov["provenance_version"], "correction-lineage-v1")
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT new_content_sha256 FROM correction_events WHERE event_id=?",
                                        (succ["correction_event_id"],)).fetchone()[0], sha256(self.NEW))

    def test_legacy_parent_remains_ineligible_for_correction(self):
        legacy = self.store.remember("Legacy unrepaired row", "user", t_valid="2026-01-01T00:00:00Z")
        self.assertEqual(provenance_decision(legacy).rejection_reasons, ("provenance_legacy",))
        with self.assertRaisesRegex(ValueError, "not eligible for correction"):
            self.correct(legacy["id"], "Legacy row rewritten", "2026-01-10T00:00:00Z", "legacy-1")
        self.assertEqual(self.store.inspect(legacy["id"])["status"], "active")
        self.assertEqual(self.store.correction_history(legacy["id"])["event_count"], 0)

    def test_correction_idempotency_and_superseded_parent_preserved(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        replay = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        self.assertEqual(replay["id"], succ["id"])
        self.assertEqual(replay.get("correction_event_id"), succ.get("correction_event_id"))
        self.assertEqual(self.store.correction_history(self.parent["id"])["event_count"], 1)
        with self.assertRaises(IdempotencyConflict):
            self.correct(self.parent["id"], self.THIRD, "2026-01-10T00:00:00Z", "correction-1")
        with self.assertRaisesRegex(ValueError, "active leaf"):
            self.correct(self.parent["id"], self.THIRD, "2026-01-12T00:00:00Z", "correction-3")
        parent_now = self.store.provenance_inspect(self.parent["id"])
        self.assertEqual(parent_now["classification"], "superseded")
        self.assertFalse(parent_now["eligible"])
        self.assertNotIn(self.parent["id"], self.ids("Project timeout"))
        event = self.store.correction_history(self.parent["id"], principal=self.principal)["events"][0]
        self.assertEqual((event["actor"], event["request_id"], event["effective_at"]),
                         ("reviewer:deploy", "correction-1", "2026-01-10T00:00:00Z"))

    def test_foreign_workspace_cannot_correct_or_see_successor(self):
        succ = self.correct(self.parent["id"], self.NEW, "2026-01-10T00:00:00Z", "correction-1")
        foreign = Store(self.path, namespace="n", workspace="elsewhere")
        with self.assertRaises(ValueError):
            foreign.correct(succ["id"], self.THIRD, "user", t_valid="2026-01-20T00:00:00Z")
        with self.assertRaises(ValueError):
            foreign.correction_history(succ["id"])
        self.assertEqual([r["id"] for r in foreign.search("Project timeout")], [])
        self.assertEqual(self.store.inspect(succ["id"])["status"], "active")


if __name__ == "__main__":
    unittest.main()
