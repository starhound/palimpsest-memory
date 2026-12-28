"""Tests for the opt-in hierarchical episodic consolidation layer.

The suite is deliberately adversarial. It exercises the real SQLite schema and
the real dispatch surface; nothing here is a benchmark and no fixture is sealed.
"""

import json
import sqlite3
import unittest

from palimpsest.cog_episodes import (
    CogEpisodesError,
    MAX_PAIRS,
    SCHEMA_VERSION,
    VERSION,
    dispatch,
)

SCOPE_A = ("ns-alpha", "workspace-1", "agent-7")
SCOPE_B = ("ns-beta", "workspace-1", "agent-7")
NOW = "2026-03-10T00:00:00Z"


def record(record_id, content, revision="r1", **extra):
    item = {"id": record_id, "revision": revision, "content": content}
    item.update(extra)
    return item


def ref(record_id, revision="r1"):
    return {"id": record_id, "revision": revision}


class Base(unittest.TestCase):
    scope = SCOPE_A

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.isolation_level = None
        self.addCleanup(self.db.close)

    def call(self, op, payload=None, scope=None):
        return dispatch(self.db, scope or self.scope, op, payload)

    def append(self, records, events, as_of=NOW, scope=None):
        return self.call(
            "event_append",
            {"records": records, "events": events, "as_of": as_of},
            scope=scope,
        )

    def event(self, event_id, episode_key, record_ref, project_key="proj-1", **extra):
        item = {
            "event_id": event_id,
            "episode_key": episode_key,
            "ref": record_ref,
            "occurred_at": "2026-03-01T00:00:00Z",
        }
        if project_key is not None:
            item["project_key"] = project_key
        item.update(extra)
        return item

    def build(self, as_of=NOW, scope=None):
        return self.call("episode_build", {"as_of": as_of}, scope=scope)

    def hierarchy(self, as_of=NOW, scope=None):
        return self.call("hierarchy_build", {"as_of": as_of}, scope=scope)

    def recall(self, records, scope=None, **payload):
        body = {"records": records, "as_of": NOW}
        body.update(payload)
        return self.call("recall", body, scope=scope)

    def tables(self):
        return [
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
        ]

    def reason_codes(self, unit):
        codes = []
        for entry in unit.get("withheld", []):
            if "reason" in entry:
                codes.append(entry["reason"])
            for nested in entry.get("withheld", []):
                codes.append(nested.get("reason"))
        return codes


class SchemaTests(Base):
    def test_schema_is_idempotent_and_prefixed(self):
        self.call("status", {})
        first = self.tables()
        self.call("status", {})
        self.assertEqual(first, self.tables())
        self.assertIn("cog_episodes_events", first)
        prefixed = [name for name in first if not name.startswith("cog_episodes_")]
        self.assertEqual(prefixed, [])

    def test_dispatch_never_commits_or_uses_executescript(self):
        class GuardedConnection(sqlite3.Connection):
            def commit(self):
                raise AssertionError("dispatch must not commit")

            def executescript(self, script):
                raise AssertionError("dispatch must not call executescript")

        guarded = sqlite3.connect(":memory:", factory=GuardedConnection)
        guarded.isolation_level = None
        self.addCleanup(guarded.close)
        records = [record("m1", "Alpha evidence")]

        def call(op, payload):
            return dispatch(guarded, SCOPE_A, op, payload)

        call("event_append", {"records": records,
                              "events": [self.event("e1", "s1", ref("m1"))]})
        call("episode_build", {"as_of": NOW})
        call("hierarchy_build", {"as_of": NOW})
        call("recall", {"records": records, "as_of": NOW})
        call("status", {})

    def test_caller_transaction_is_authoritative(self):
        self.db.execute("BEGIN")
        self.append([record("m1", "Alpha evidence")], [self.event("e1", "s1", ref("m1"))])
        self.db.execute("ROLLBACK")
        status = self.call("status", {})
        self.assertEqual(status["counts"]["events"], 0)
        self.assertEqual(status["counts"]["episodes"], 0)

    def test_schema_version_mismatch_fails_closed(self):
        self.call("status", {})
        self.db.execute(
            "UPDATE cog_episodes_meta SET meta_value = ? WHERE meta_key = 'schema_version'",
            ("999",),
        )
        with self.assertRaises(CogEpisodesError):
            self.call("status", {})
        self.assertTrue(SCHEMA_VERSION)

    def test_row_factory_is_not_modified(self):
        self.assertIsNone(self.db.row_factory)
        self.call("status", {})
        self.assertIsNone(self.db.row_factory)
        self.db.row_factory = sqlite3.Row
        status = self.call("status", {})
        self.assertEqual(status["schema_version"], SCHEMA_VERSION)
        self.assertIs(self.db.row_factory, sqlite3.Row)


class ValidationTests(Base):
    def test_scope_must_be_three_trusted_strings(self):
        for scope in (
            ("only-two", "parts"),
            ("", "w", "p"),
            ("n", " w", "p"),
            ("n", "w", 7),
            ("n", "w", "p\x00x"),
        ):
            with self.assertRaises(CogEpisodesError, msg=repr(scope)):
                dispatch(self.db, scope, "status", {})

    def test_operation_and_payload_validation(self):
        with self.assertRaises(CogEpisodesError) as caught:
            self.call("nope", {})
        self.assertIn("status", str(caught.exception))
        for op in ("", None, 3):
            with self.assertRaises(CogEpisodesError):
                dispatch(self.db, self.scope, op, {})
        for payload in ([], "x", 5):
            with self.assertRaises(CogEpisodesError):
                dispatch(self.db, self.scope, "status", payload)
        with self.assertRaises(CogEpisodesError):
            dispatch(None, self.scope, "status", {})

    def test_records_are_required_and_shape_checked(self):
        with self.assertRaises(CogEpisodesError):
            self.call("event_append", {"events": [self.event("e1", "s1", ref("m1"))]})
        bad = [
            "not-a-list",
            [{"id": "m1"}],
            [{"id": "m1", "revision": "r1", "content": 5}],
            [{"id": "", "revision": "r1", "content": "x"}],
            [{"id": "m1", "revision": "r1", "content": "x", "metadata": []}],
            [record("m1", "x"), record("m1", "y")],
            [record("m1", "x" * 40000)],
            [record("m1", "nul\x00byte")],
        ]
        for records in bad:
            with self.assertRaises(CogEpisodesError, msg=repr(records)[:60]):
                self.call("separate", {"records": records})
        self.call("separate", {"records": [record("m1", "x")]})
        with self.assertRaises(CogEpisodesError):
            self.call("separate", {"records": [record("m1", "x", namespace="other")]})

    def test_event_shape_validation(self):
        records = [record("m1", "Alpha")]
        bad_events = [
            "x",
            [],
            [self.event("e1", "s1", ref("m2"))],
            [self.event("e1", "s1", ref("m1", "r9"))],
            [self.event("e1", "", ref("m1"))],
            [self.event("e1", "s1", "ref")],
            [self.event("e1", "s1", ref("m1"), sequence=True)],
            [self.event("e1", "s1", ref("m1"), occurred_at="yesterday")],
            [self.event("e1", "s1", ref("m1"), expires_at="2026-02-01T00:00:00Z")],
            [self.event("e1", "s1", ref("m1"), project_key=7)],
        ]
        for events in bad_events:
            with self.assertRaises(CogEpisodesError, msg=repr(events)[:80]):
                self.append(records, events)

    def test_bounds_are_enforced(self):
        records = [record("m1", "Alpha")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        for payload in (
            {"records": records, "limit": 0},
            {"records": records, "limit": 1000},
            {"records": records, "limit": True},
            {"records": records, "events_per_unit": 0},
            {"records": records, "levels": []},
            {"records": records, "levels": ["session"]},
            {"records": records, "levels": ["episode", "episode"]},
            {"records": records, "similarity_threshold": 2},
            {"records": records, "similarity_threshold": "high"},
            {"records": records, "episode_ids": ["x", "x"]},
        ):
            with self.assertRaises(CogEpisodesError, msg=repr(payload)):
                self.call("recall", payload)
        with self.assertRaises(CogEpisodesError):
            self.call("forget", {"tombstones": []})
        with self.assertRaises(CogEpisodesError):
            self.call("correct", {"records": records, "corrections": []})

    def test_unknown_payload_keys_are_ignored(self):
        records = [record("m1", "Alpha")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        out = self.call("status", {"unexpected": {"nested": True}})
        self.assertEqual(out["op"], "status")
        self.assertEqual(json.loads(json.dumps(out)), out)


class HierarchyTests(Base):
    def seed(self):
        records = [
            record("m1", "Deploy window is 2026-03-01 at 02:00 UTC."),
            record("m2", "Deploy window is 2026-04-01 at 02:00 UTC."),
            record("m3", "Release 1.2.0 approved by Mira."),
        ]
        events = [
            self.event("e1", "s1", ref("m1"), occurred_at="2026-03-01T03:00:00Z"),
            self.event("e2", "s1", ref("m2"), occurred_at="2026-03-01T04:00:00Z"),
            self.event("e3", "s2", ref("m3"), occurred_at="2026-03-01T05:00:00Z"),
        ]
        self.append(records, events)
        return records

    def test_events_build_episodes_and_projects(self):
        self.seed()
        built = self.build()
        self.assertEqual(built["counts"]["built"], 2)
        episodes = {entry["episode_key"]: entry for entry in built["built"]}
        self.assertEqual(episodes["s1"]["event_count"], 2)
        self.assertEqual(episodes["s1"]["project_key"], "proj-1")
        self.assertEqual(episodes["s1"]["started_at"], "2026-03-01T03:00:00Z")
        self.assertEqual(episodes["s1"]["ended_at"], "2026-03-01T04:00:00Z")
        self.assertRegex(episodes["s1"]["episode"]["revision"], r"^ep1-[0-9a-f]{32}$")
        projects = self.hierarchy()
        self.assertEqual(projects["counts"]["built"], 1)
        self.assertEqual(projects["built"][0]["episode_count"], 2)
        self.assertRegex(projects["built"][0]["project"]["revision"], r"^pr1-[0-9a-f]{32}$")

    def test_every_derived_reference_is_id_and_revision(self):
        self.seed()
        output = self.call("rebuild", {"as_of": NOW})
        refs = []
        refs.extend(entry["episode"] for entry in output["episodes"]["built"])
        refs.extend(entry["project"] for entry in output["projects"]["built"])
        for item in refs:
            self.assertEqual(sorted(item), ["id", "revision"])
            self.assertIsInstance(item["id"], str)
            self.assertIsInstance(item["revision"], str)

    def test_rebuild_is_deterministic(self):
        self.seed()
        first = self.call("rebuild", {"as_of": NOW})
        second = self.call("rebuild", {"as_of": NOW})
        self.assertEqual(
            [(e["episode_key"], e["episode"]["revision"]) for e in first["episodes"]["built"]],
            [(e["episode_key"], e["episode"]["revision"]) for e in second["episodes"]["built"]],
        )
        self.assertEqual(
            [p["project"]["revision"] for p in first["projects"]["built"]],
            [p["project"]["revision"] for p in second["projects"]["built"]],
        )

    def test_new_event_marks_rebuild_pending_and_changes_revision(self):
        records = self.seed()
        self.build()
        before = self.recall(records, levels=["episode"])
        pending = self.call("status", {})["counts"]["pending_events"]
        self.assertEqual(pending, 0)

        self.append(
            [record("m4", "Rollback rehearsed on 2026-03-02.")],
            [self.event("e4", "s1", ref("m4"), occurred_at="2026-03-02T00:00:00Z")],
        )
        pending = self.call("status", {})["counts"]["pending_events"]
        self.assertEqual(pending, 1)
        stale = self.recall(records + [record("m4", "Rollback rehearsed on 2026-03-02.")],
                            levels=["episode"])
        self.assertTrue(stale["complete"])
        old = {unit["id"]: unit for unit in before["units"]}
        new = {unit["id"]: unit for unit in stale["units"]}
        self.assertEqual(old.keys(), new.keys())
        for key in old:
            self.assertEqual(old[key]["revision"], new[key]["revision"])
            self.assertEqual(old[key]["event_count"], new[key]["event_count"])

        self.build()
        rebuilt = self.recall(
            records + [record("m4", "Rollback rehearsed on 2026-03-02.")],
            levels=["episode"],
            events_per_unit=8,
        )
        changed = {unit["id"]: unit for unit in rebuilt["units"]}
        s1_old = [u for u in old.values() if u["episode_key"] == "s1"][0]
        s1_new = [u for u in changed.values() if u["episode_key"] == "s1"][0]
        self.assertNotEqual(s1_old["revision"], s1_new["revision"])
        self.assertEqual(s1_new["event_count"], 3)
        self.assertEqual(self.call("status", {})["counts"]["pending_events"], 0)

    def test_blocked_member_beyond_display_limit_withholds_episode(self):
        records = [record("m1", "First deployment note."),
                   record("m2", "Corrected rollback action.")]
        self.append(records, [
            self.event("e1", "deploy", ref("m1"), sequence=0),
            self.event("e2", "deploy", ref("m2"), sequence=1),
        ])
        self.call("correct", {"records": records + [record("m3", "Replacement rollback.")],
            "corrections": [{"prior": ref("m2"), "replacement": ref("m3")} ]})
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records, levels=["episode"], events_per_unit=1)
        self.assertEqual(out["units"], [])
        self.assertFalse(out["complete"])
        self.assertNotIn("event_timeline", out["withheld"][0])
        self.assertNotIn("m2", json.dumps(out["withheld"]))

    def test_revoked_member_beyond_display_limit_withholds_episode(self):
        records = [record("m1", "First deployment note."),
                   record("m2", "Revoked rollback note.")]
        self.append(records, [
            self.event("e1", "deploy", ref("m1"), sequence=0),
            self.event("e2", "deploy", ref("m2"), sequence=1),
        ])
        self.call("forget", {"tombstones": [{"id": "m2", "revision": "r1"}]})
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records, levels=["episode"], events_per_unit=1)
        self.assertEqual(out["units"], [])
        self.assertFalse(out["complete"])
        self.assertNotIn("event_timeline", out["withheld"][0])
        self.assertNotIn("m2", json.dumps(out["withheld"]))

    def test_episode_recall_reports_event_and_known_times_sequence_gaps_and_conflicts(self):
        records = [record("m1", "Deployment failed."), record("m2", "Rollback applied."),
                   record("m3", "Deployment succeeded.")]
        self.append(records, [
            self.event("e1", "deploy", ref("m1"), sequence=0,
                       occurred_at="2026-03-01T03:00:00Z"),
            self.event("e2", "deploy", ref("m2"), sequence=2,
                       occurred_at="2026-03-01T02:00:00Z"),
            self.event("e3", "deploy", ref("m3"), sequence=3,
                       occurred_at="2026-03-01T04:00:00Z"),
        ], as_of="2026-03-10T00:00:00Z")
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records, levels=["episode"], events_per_unit=1)
        unit = out["units"][0]
        self.assertEqual(len(unit["evidence"]), 1)
        self.assertEqual(len(unit["event_timeline"]), 1)
        self.assertTrue(unit["timeline_truncated"])
        self.assertEqual(unit["sequence_gaps"], [])
        self.assertEqual(unit["sequence_conflicts"], [])
        self.assertNotIn("m2", json.dumps(unit))
        self.assertNotIn("m3", json.dumps(unit))

        out = self.recall(records, levels=["episode"], events_per_unit=3)
        unit = out["units"][0]
        self.assertEqual([entry["ref"]["id"] for entry in unit["event_timeline"]],
                         ["m1", "m2", "m3"])
        self.assertFalse(unit["timeline_truncated"])
        self.assertEqual(unit["event_timeline"][0]["occurred_at"], "2026-03-01T03:00:00Z")
        self.assertEqual(unit["event_timeline"][0]["known_at"], "2026-03-10T00:00:00Z")
        self.assertEqual(unit["sequence_gaps"], [{"after": 0, "before": 2}])
        self.assertEqual(unit["sequence_conflicts"], [{"earlier_sequence": 0,
                         "later_sequence": 2, "earlier_occurred_at": "2026-03-01T03:00:00Z",
                         "later_occurred_at": "2026-03-01T02:00:00Z"}])

    def test_auto_sequences_and_explicit_sequence_order(self):
        records = [record("m1", "First"), record("m2", "Second")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        self.append(records, [self.event("e2", "s1", ref("m2"))])
        rows = self.db.execute(
            "SELECT event_id, sequence FROM cog_episodes_events ORDER BY sequence"
        ).fetchall()
        self.assertEqual(rows, [("e1", 0), ("e2", 1)])
        with self.assertRaises(CogEpisodesError):
            self.append(
                [record("m3", "Third")],
                [self.event("e3", "s1", ref("m3"), sequence=0)],
            )

    def test_project_key_conflict_is_reported_not_merged(self):
        records = [record("m1", "Alpha"), record("m2", "Beta")]
        self.append(
            records,
            [
                self.event("e1", "s1", ref("m1"), project_key="proj-1"),
                self.event("e2", "s1", ref("m2"), project_key="proj-2"),
            ],
        )
        built = self.build()
        self.assertEqual(built["counts"]["conflicted"], 1)
        self.assertEqual(built["conflicted"][0]["project_keys"], ["proj-1", "proj-2"])
        self.assertIsNone(built["built"][0]["project_key"])
        self.assertEqual(built["built"][0]["state"], "conflicted")
        projects = self.hierarchy()
        self.assertEqual(projects["built"], [])
        self.assertEqual(len(projects["unassigned"]), 1)
        recall = self.recall(records)
        episode = [u for u in recall["units"] if u["level"] == "episode"][0]
        self.assertEqual(episode["state"], "conflicted")
        self.assertEqual(episode["project_key_conflict"], ["proj-1", "proj-2"])
        self.assertFalse([u for u in recall["units"] if u["level"] == "project"])

    def test_hierarchy_prunes_stale_project(self):
        records = [record("m1", "Alpha"), record("m2", "Beta")]
        self.append(records, [self.event("e1", "s1", ref("m1"), project_key="proj-1")])
        self.build()
        self.hierarchy()
        first = self.call("inspect", {})
        self.assertEqual(len(first["projects"]), 1)

        self.append(
            [record("m2", "Beta")],
            [self.event("e2", "s1", ref("m2"), project_key="proj-2")],
        )
        rebuilt = self.call("rebuild", {"as_of": NOW})
        self.assertEqual(rebuilt["projects"]["pruned"][0]["project_key"], "proj-1")
        after = self.call("inspect", {})
        self.assertEqual(after["projects"], [])
        self.assertEqual(after["episodes"][0]["state"], "conflicted")

    def test_episode_keys_filter_and_prune_empty_key(self):
        records = [record("m1", "Alpha")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        built = self.call("episode_build", {"episode_keys": ["s1", "ghost"], "as_of": NOW})
        self.assertEqual(built["counts"]["built"], 1)
        self.assertEqual(built["counts"]["pruned"], 1)
        self.assertEqual(built["pruned"][0]["episode_key"], "ghost")

    def test_event_append_is_idempotent_and_immutable(self):
        records = [record("m1", "Alpha")]
        event = self.event("e1", "s1", ref("m1"))
        first = self.append(records, [event])
        second = self.append(records, [dict(event)])
        self.assertEqual(first["counts"]["appended"], 1)
        self.assertEqual(second["counts"]["existing"], 1)
        self.assertEqual(
            first["appended"][0]["event"], second["existing"][0]["event"]
        )
        with self.assertRaises(CogEpisodesError):
            self.append([record("m1", "Alpha changed")], [dict(event)])
        with self.assertRaises(CogEpisodesError):
            self.append(
                records,
                [self.event("e1", "s1", ref("m1"), occurred_at="2026-03-01T09:00:00Z")],
            )

    def test_episode_and_project_ids_are_scope_bound(self):
        records = [record("m1", "Alpha")]
        events = [self.event("e1", "s1", ref("m1"))]
        self.append(records, events)
        self.append(records, events, scope=SCOPE_B)
        a = self.build()
        b = self.build(scope=SCOPE_B)
        self.assertNotEqual(
            a["built"][0]["episode"]["id"], b["built"][0]["episode"]["id"]
        )
        self.assertNotEqual(
            a["built"][0]["episode"]["revision"], b["built"][0]["episode"]["revision"]
        )


class RecallTests(Base):
    def seed(self, scope=None):
        records = [
            record("m1", "Deploy window is 2026-03-01 at 02:00 UTC."),
            record("m2", "Deploy window is 2026-04-01 at 02:00 UTC."),
            record("m3", "Release 1.2.0 approved by Mira."),
        ]
        events = [
            self.event("e1", "s1", ref("m1"), occurred_at="2026-03-01T03:00:00Z"),
            self.event("e2", "s1", ref("m2"), occurred_at="2026-03-01T04:00:00Z"),
            self.event("e3", "s2", ref("m3"), occurred_at="2026-03-01T05:00:00Z"),
        ]
        self.append(records, events, scope=scope)
        self.call("rebuild", {"as_of": NOW}, scope=scope)
        return records

    def test_recall_is_extractive_and_stores_no_content(self):
        records = self.seed()
        out = self.recall(records)
        self.assertTrue(out["complete"])
        self.assertFalse(out["policy"]["executes_recalled_text"])
        self.assertEqual(out["policy"]["promotion"], "none")
        by_ref = {item["id"]: item["content"] for item in records}
        summaries = {unit["id"]: unit["summary"] for unit in out["units"]}
        for unit in out["units"]:
            for item in unit.get("evidence", []):
                self.assertIn(item["excerpt"], by_ref[item["ref"]["id"]])
                self.assertTrue(item["excerpt_verbatim"])
                self.assertIn(item["excerpt"], unit["summary"])
        for summary in summaries.values():
            for part in summary.split(" | "):
                self.assertTrue(any(part in content for content in by_ref.values()))
        marker = "Deploy window is 2026-03-01 at 02:00 UTC."
        for table in self.tables():
            rows = self.db.execute("SELECT * FROM %s" % table).fetchall()
            self.assertNotIn(marker, repr(rows))

    def test_recall_without_live_records_withholds_everything(self):
        self.seed()
        out = self.call("recall", {"as_of": NOW})
        self.assertFalse(out["complete"])
        self.assertEqual(out["units"], [])
        self.assertTrue(out["withheld"])
        self.assertIn("unavailable", self.reason_codes(out["withheld"][0]))
        self.assertNotIn("summary", out["withheld"][0])
        self.assertNotIn("evidence", out["withheld"][0])

    def test_stale_revision_withheld(self):
        records = self.seed()
        stale = [dict(item) for item in records]
        stale[0]["revision"] = "r2"
        out = self.recall(stale)
        self.assertFalse(out["complete"])
        withheld = out["withheld"][0]
        self.assertIn("stale_revision", self.reason_codes(withheld))
        self.assertNotIn("summary", withheld)
        self.assertNotIn("Deploy window", json.dumps(withheld))

    def test_content_changed_under_same_revision_withheld(self):
        records = self.seed()
        tampered = [dict(item) for item in records]
        tampered[0]["content"] = "Deploy window is 2026-03-03 at 02:00 UTC."
        out = self.recall(tampered)
        self.assertFalse(out["complete"])
        self.assertIn("content_changed", self.reason_codes(out["withheld"][0]))

    def test_missing_record_withheld(self):
        records = self.seed()
        out = self.recall(records[1:])
        self.assertFalse(out["complete"])
        self.assertIn("unavailable", self.reason_codes(out["withheld"][0]))

    def test_bounded_retrieval_and_truncation(self):
        records = []
        events = []
        for index in range(5):
            records.append(record("m%d" % index, "Observation number %d" % index))
            events.append(
                self.event(
                    "e%d" % index,
                    "s%d" % index,
                    ref("m%d" % index),
                    occurred_at="2026-03-0%dT00:00:00Z" % (index + 1),
                )
            )
        self.append(records, events)
        extra = record("m5", "Follow-up observation on the newest episode.")
        self.append(
            [extra],
            [
                self.event(
                    "e4b",
                    "s4",
                    ref("m5"),
                    occurred_at="2026-03-05T12:00:00Z",
                )
            ],
        )
        records.append(extra)
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records, limit=2, levels=["episode"])
        self.assertEqual(len(out["units"]), 2)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["retrieval"]["episodes_matched"], 5)
        newest = [unit["episode_key"] for unit in out["units"]]
        self.assertEqual(newest, ["s4", "s3"])

        many = self.recall(records, limit=1, events_per_unit=1, levels=["episode"])
        self.assertEqual(len(many["units"]), 1)
        self.assertTrue(many["units"][0]["evidence_truncated"])
        self.assertEqual(len(many["units"][0]["evidence"]), 1)

    def test_recall_id_filter_and_unknown(self):
        records = self.seed()
        known = self.call("inspect", {})["episodes"][0]["ref"]["id"]
        out = self.recall(records, episode_ids=[known, "cogep_missing"], levels=["episode"])
        self.assertEqual([unit["id"] for unit in out["units"]], [known])
        self.assertEqual(out["unknown"][0]["id"], "cogep_missing")
        self.assertFalse(out["complete"])
        empty = self.recall(records, episode_ids=[], levels=["episode"])
        self.assertEqual(empty["units"], [])
        self.assertTrue(empty["complete"])

    def test_scoped_isolation_of_identical_ids(self):
        self.seed()
        other = [
            record("m1", "Beta scope evidence about Cedar."),
            record("m2", "Beta scope note about Mira."),
            record("m3", "Beta scope release note."),
        ]
        self.append(
            other,
            [
                self.event("e1", "s1", ref("m1")),
                self.event("e2", "s1", ref("m2")),
                self.event("e3", "s2", ref("m3")),
            ],
            scope=SCOPE_B,
        )
        self.call("rebuild", {"as_of": NOW}, scope=SCOPE_B)
        alpha = self.recall(
            [
                record("m1", "Deploy window is 2026-03-01 at 02:00 UTC."),
                record("m2", "Deploy window is 2026-04-01 at 02:00 UTC."),
                record("m3", "Release 1.2.0 approved by Mira."),
            ]
        )
        self.assertNotIn("Beta scope evidence", json.dumps(alpha))
        beta = self.recall(other, scope=SCOPE_B)
        self.assertIn("Beta scope evidence", json.dumps(beta))
        beta_episode = [u for u in beta["units"] if u["level"] == "episode"]
        self.assertTrue(beta_episode)
        cross = self.recall(
            other, scope=SCOPE_A, episode_ids=[beta_episode[0]["id"]], levels=["episode"]
        )
        self.assertEqual(cross["units"], [])
        self.assertEqual(cross["unknown"][0]["reason"], "not_found")

    def test_forget_hides_resupplied_record_and_is_idempotent(self):
        records = self.seed()
        forgotten = self.call(
            "forget", {"tombstones": [{"id": "m1", "revision": "r1", "reason": "subject request"}]}
        )
        self.assertEqual(forgotten["counts"]["created"], 1)
        self.assertGreaterEqual(forgotten["counts"]["affected_episodes"], 1)
        again = self.call("forget", {"tombstones": [{"id": "m1"}]})
        self.assertEqual(again["counts"]["existing"], 1)
        self.assertEqual(again["counts"]["created"], 0)
        out = self.recall(records)
        self.assertFalse(out["complete"])
        self.assertIn("forgotten", self.reason_codes(out["withheld"][0]))
        self.assertNotIn("Deploy window is 2026-03-01", json.dumps(out))

    def test_tombstone_is_scope_local(self):
        records = self.seed()
        self.call("forget", {"tombstones": [{"id": "m1"}]}, scope=SCOPE_B)
        self.assertTrue(self.recall(records)["complete"])
        other = [
            record("m1", "Beta scope evidence."),
            record("m2", "Beta second."),
            record("m3", "Beta third."),
        ]
        self.append(
            other,
            [
                self.event("e1", "s1", ref("m1")),
                self.event("e2", "s1", ref("m2")),
                self.event("e3", "s2", ref("m3")),
            ],
            scope=SCOPE_B,
        )
        self.call("rebuild", {"as_of": NOW}, scope=SCOPE_B)
        self.assertFalse(self.recall(other, scope=SCOPE_B)["complete"])

    def test_event_expiry_bounds_visibility(self):
        records = [record("m1", "Ephemeral note about Cedar.")]
        self.append(
            records,
            [
                self.event(
                    "e1",
                    "s1",
                    ref("m1"),
                    expires_at="2026-03-05T00:00:00Z",
                )
            ],
        )
        self.call("rebuild", {"as_of": NOW})
        before = self.recall(records, as_of="2026-03-02T00:00:00Z")
        self.assertTrue(before["complete"])
        after = self.recall(records, as_of="2026-03-10T00:00:00Z")
        self.assertFalse(after["complete"])
        self.assertIn("expired", self.reason_codes(after["withheld"][0]))
        self.assertNotIn("Ephemeral note", json.dumps(after))

    def test_record_metadata_expiry_bounds_visibility(self):
        expired = record("m1", "Metadata expiry note.", metadata={"expires_at": "2026-03-05T00:00:00Z"})
        self.append([expired], [self.event("e1", "s1", ref("m1"))])
        self.call("rebuild", {"as_of": NOW})
        out = self.recall([expired])
        self.assertFalse(out["complete"])
        self.assertIn("expired", self.reason_codes(out["withheld"][0]))
        with self.assertRaises(CogEpisodesError):
            self.recall([record("m1", "x", metadata={"expires_at": "not-a-date"})])

    def test_correction_supersedes_without_emitting_prior(self):
        records = self.seed()
        replacement = record("m4", "Deploy window moved to 2026-03-08 at 02:00 UTC.")
        corrected = self.call(
            "correct",
            {
                "records": records + [replacement],
                "corrections": [
                    {
                        "prior": ref("m1"),
                        "replacement": ref("m4"),
                        "reason": "rescheduled",
                    }
                ],
            },
        )
        self.assertEqual(corrected["counts"]["created"], 1)
        self.assertRegex(corrected["supersessions"][0]["ref"]["revision"], r"^cs1-")
        out = self.recall(records + [replacement])
        self.assertTrue(out["complete"])
        episode = [u for u in out["units"] if u["level"] == "episode"
                   and u["episode_key"] == "s1"][0]
        self.assertEqual(
            [entry["superseded_by"]["id"] for entry in episode["superseded"]], ["m4"]
        )
        self.assertNotIn("2026-03-01", episode["summary"])
        self.assertNotIn("m1", json.dumps(episode["citations"]))
        self.assertNotIn("m1", json.dumps(episode["event_timeline"]))

        blocked = self.recall(records)
        self.assertFalse(blocked["complete"])
        self.assertIn("replacement_unavailable", self.reason_codes(blocked["withheld"][0]))
        expired = dict(replacement, metadata={'expires_at': NOW})
        self.assertEqual(self.recall(records + [expired])['units'], blocked['units'])
        self.call('forget', {'tombstones': [dict(ref('m4'), reason='withdrawn')]})
        self.assertEqual(self.recall(records + [replacement])['units'], blocked['units'])

    def test_correction_stale_when_prior_advanced(self):
        records = self.seed()
        replacement = record("m4", "Deploy window moved to 2026-03-08.")
        self.call(
            "correct",
            {
                "records": records + [replacement],
                "corrections": [{"prior": ref("m1"), "replacement": ref("m4")}],
            },
        )
        advanced = [dict(item) for item in records]
        advanced[0] = record("m1", "Deploy window is 2026-03-01 at 02:00 UTC.", revision="r2")
        out = self.recall(advanced + [replacement])
        self.assertFalse(out["complete"])
        self.assertIn("correction_stale", self.reason_codes(out["withheld"][0]))

    def test_correction_requires_distinct_ids_and_live_evidence(self):
        records = self.seed()
        with self.assertRaises(CogEpisodesError):
            self.call(
                "correct",
                {
                    "records": records,
                    "corrections": [{"prior": ref("m1"), "replacement": ref("m1", "r2")}],
                },
            )
        with self.assertRaises(CogEpisodesError):
            self.call(
                "correct",
                {
                    "records": records,
                    "corrections": [{"prior": ref("m1"), "replacement": ref("m9")}],
                },
            )

    def test_recall_interference_preserves_both_refs(self):
        records = self.seed()
        out = self.recall(records)
        episode = [u for u in out["units"] if u["level"] == "episode"
                   and u["episode_key"] == "s1"][0]
        self.assertEqual(len(episode["evidence"]), 2)
        self.assertTrue(episode["interference"])
        pair = episode["interference"][0]
        self.assertEqual(pair["relation"], "near_twin")
        self.assertEqual(pair["reasons"], ["dates"])
        self.assertFalse(pair["merge_safe"])
        self.assertEqual({pair["a"]["id"], pair["b"]["id"]}, {"m1", "m2"})

    def test_project_unit_is_built_from_live_child_evidence(self):
        records = self.seed()
        out = self.recall(records, levels=["project"])
        self.assertEqual(len(out["units"]), 1)
        project = out["units"][0]
        self.assertEqual(project["level"], "project")
        self.assertEqual(len(project["episodes"]), 2)
        contents = [item["content"] for item in records]
        for part in project["summary"].split(" | "):
            self.assertTrue(any(part in content for content in contents))
        record_refs = {(item["id"], item["revision"]) for item in records}
        for citation in project["citations"]:
            self.assertIn((citation["id"], citation["revision"]), record_refs)

    def test_project_withheld_when_child_evidence_is_stale(self):
        records = self.seed()
        stale = [dict(item) for item in records]
        stale[0]["revision"] = "r2"
        out = self.recall(stale, levels=["project"])
        self.assertEqual(out["units"], [])
        project = out["withheld"][0]
        self.assertEqual(project["level"], "project")
        nested = project["withheld"][0]["withheld"]
        self.assertIn("stale_revision", [entry["reason"] for entry in nested])
        self.assertNotIn('ref', nested[0])
        self.assertNotIn("summary", project)

    def test_missing_members_never_create_partial_summaries(self):
        from palimpsest import cog_episodes

        records = self.seed()
        self.db.execute('DELETE FROM %s' % cog_episodes.EPISODE_EVENTS)
        self.assertFalse(self.recall(records)['units'])
        self.db.execute('DELETE FROM %s' % cog_episodes.PROJECT_EPISODES)
        self.assertFalse(self.recall(records, levels=['project'])['units'])

    def test_project_withheld_when_child_is_revoked(self):
        # Revocation mid-flight: the child is no longer in the caller's
        # authorized set, so the whole project summary must disappear rather
        # than be returned with the remaining children.
        records = self.seed()
        out = self.recall(records[1:], levels=["project"])
        self.assertEqual(out["units"], [])
        self.assertFalse(out["complete"])
        project = out["withheld"][0]
        self.assertEqual(project["level"], "project")
        nested = project["withheld"][0]["withheld"]
        self.assertIn("unavailable", [entry["reason"] for entry in nested])
        self.assertNotIn("summary", project)
        self.assertNotIn("Deploy window", json.dumps(project))

    def test_withheld_metadata_does_not_expose_revoked_child_id(self):
        # Withholding is not enough if the withheld payload names the child:
        # the identifier would confirm existence and revision of content the
        # caller is no longer allowed to read.
        records = self.seed()
        out = self.recall(records[1:], levels=["project"])
        self.assertFalse(out["complete"])
        blob = json.dumps(out)
        for revoked in ("m1", "r1"):
            self.assertNotIn('"%s"' % revoked, blob)
        self.assertNotIn("m1", blob)

    def test_missing_member_diagnostics_identical_before_and_after_expiry_and_forget(self):
        records = [record('private-child', 'Cedar', revision='private-rev')]
        child = ref('private-child', 'private-rev')
        self.append(records, [self.event('entry', 'day', child, expires_at='2026-03-05T00:00:00Z')])
        self.call('rebuild', {'as_of': NOW})
        early = '2026-03-04T00:00:00Z'
        live = self.recall(records, as_of=early)
        self.assertEqual([u['citations'] for u in live['units']], [[child], [child]])
        absent = self.recall([], as_of=early)['withheld']
        self.assertEqual(self.recall([])['withheld'], absent)
        self.call('forget', {'tombstones': [dict(child, reason='subject request')]})
        for when in (early, NOW):
            out = self.recall([], as_of=when)
            self.assertEqual(out['units'], [])
            self.assertEqual(out['withheld'], absent)
            episode, project = out['withheld']
            diagnostic = [{'status': 'withheld', 'reason': 'unavailable'}]
            self.assertEqual(episode['withheld'], diagnostic)
            self.assertEqual(project['withheld'][0]['withheld'], diagnostic)
            for value in child.values():
                self.assertNotIn(value, json.dumps(out))

    def test_revoked_and_expired_child_does_not_disclose_id(self):
        # Authorization must be decided before the expiry branch: a record that
        # is both revoked and expired used to disclose its id via "expired".
        records = [record("m1", "Ephemeral note about Cedar.")]
        self.append(
            records,
            [self.event("e1", "s1", ref("m1"), expires_at="2026-03-05T00:00:00Z")],
        )
        self.call("rebuild", {"as_of": NOW})
        out = self.recall([], levels=["project"])
        self.assertFalse(out["complete"])
        blob = json.dumps(out)
        self.assertNotIn('"m1"', blob)
        self.assertIn("unavailable", [entry["reason"]
                                      for entry in out["withheld"][0]["withheld"][0]["withheld"]])

    def test_revoked_and_forgotten_child_does_not_disclose_id(self):
        # Same for the tombstone branch: forgotten + revoked must not name it.
        records = [record("m1", "Note about Cedar.")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        self.call("rebuild", {"as_of": NOW})
        self.call("forget", {"tombstones": [{"id": "m1", "revision": "r1",
                                             "reason": "subject request"}]})
        out = self.recall([], levels=["project"])
        self.assertFalse(out["complete"])
        self.assertNotIn('"m1"', json.dumps(out))

    def test_project_withheld_when_child_is_expired(self):
        expired = record("m1", "Metadata expiry note.",
                         metadata={"expires_at": "2026-03-05T00:00:00Z"})
        self.append([expired], [self.event("e1", "s1", ref("m1"))])
        self.call("rebuild", {"as_of": NOW})
        out = self.recall([expired], levels=["project"])
        self.assertEqual(out["units"], [])
        self.assertFalse(out["complete"])
        project = out["withheld"][0]
        nested = project["withheld"][0]["withheld"]
        self.assertIn("expired", [entry["reason"] for entry in nested])
        self.assertNotIn("summary", project)

    def test_project_revision_changes_when_hierarchy_changes(self):
        self.seed()
        first = self.call("inspect", {})["projects"][0]["ref"]
        self.append(
            [record("m4", "Extra episode in the same project.")],
            [self.event("e4", "s3", ref("m4"), occurred_at="2026-03-03T00:00:00Z")],
        )
        rebuilt = self.call("rebuild", {"as_of": NOW})
        second = rebuilt["projects"]["built"][0]["project"]["revision"]
        self.assertEqual(rebuilt["projects"]["built"][0]["episode_count"], 3)
        self.assertNotEqual(first["revision"], second)

    def test_project_episode_bound_is_reported(self):
        records, events = [], []
        for index in range(9):
            records.append(record("m%d" % index, "Episode note %d" % index))
            events.append(
                self.event(
                    "e%d" % index,
                    "s%d" % index,
                    ref("m%d" % index),
                    occurred_at="2026-03-01T0%d:00:00Z" % index,
                )
            )
        self.append(records, events)
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records, levels=["project"])
        self.assertEqual(out["units"], [])
        self.assertIn(
            "project_episode_limit",
            [entry["reason"] for entry in out["withheld"][0]["withheld"]],
        )


class PatternSeparationTests(Base):
    def separate(self, records, **payload):
        body = {"records": records, "as_of": NOW}
        body.update(payload)
        return self.call("separate", body)

    def relation(self, out, left, right):
        for pair in out["pairs"]:
            if {pair["a"]["id"], pair["b"]["id"]} == {left, right}:
                return pair
        self.fail("pair %s/%s not reported" % (left, right))

    def test_true_duplicate_vs_near_twin(self):
        out = self.separate(
            [
                record("m1", "Cedar backup runs at 02:00 UTC."),
                record("m2", "Cedar backup runs at 02:00 UTC."),
                record("m3", "Cedar backup runs at 03:00 UTC."),
            ]
        )
        duplicate = self.relation(out, "m1", "m2")
        self.assertEqual(duplicate["relation"], "duplicate")
        self.assertTrue(duplicate["merge_safe"])
        twin = self.relation(out, "m1", "m3")
        self.assertEqual(twin["relation"], "near_twin")
        self.assertFalse(twin["merge_safe"])
        self.assertIn("numbers", twin["reasons"])
        self.assertEqual(twin["discriminative"]["numbers_only_b"], ["03"])
        self.assertEqual(out["dropped"], [])
        self.assertTrue(out["policy"]["preserves_all_inputs"])
        self.assertEqual(len(out["records"]), 3)

    def test_opposite_polarity_is_conflict_and_both_are_preserved(self):
        out = self.separate(
            [
                record("m1", "Backups are enabled nightly."),
                record("m2", "Backups are not enabled nightly."),
            ]
        )
        pair = self.relation(out, "m1", "m2")
        self.assertEqual(pair["relation"], "conflict")
        self.assertEqual(pair["reasons"], ["opposite_polarity"])
        self.assertEqual(pair["discriminative"]["polarity"], {"a": "affirmative", "b": "negative"})
        self.assertFalse(pair["merge_safe"])
        self.assertEqual(out["counts"]["conflict_pairs"], 1)

    def test_antonym_polarity_is_conflict(self):
        out = self.separate(
            [
                record("m1", "Writes are allowed on Fridays."),
                record("m2", "Writes are denied on Fridays."),
            ]
        )
        pair = self.relation(out, "m1", "m2")
        self.assertEqual(pair["relation"], "conflict")
        self.assertTrue(pair["reasons"][0].startswith("antonym:"))

    def test_versions_dates_and_numbers_are_discriminative(self):
        out = self.separate(
            [
                record("m1", "Release 1.2.0 approved by Mira."),
                record("m2", "Release 1.3.0 approved by Mira."),
                record("m3", "Deploy is scheduled for 2026-03-01."),
                record("m4", "Deploy is scheduled for 2026-03-02."),
                record("m5", "Request timeout is 30 seconds."),
                record("m6", "Request timeout is 60 seconds."),
            ]
        )
        versions = self.relation(out, "m1", "m2")
        self.assertEqual(versions["relation"], "near_twin")
        self.assertIn("versions", versions["reasons"])
        self.assertEqual(versions["discriminative"]["versions_only_a"], ["1.2.0"])
        dates = self.relation(out, "m3", "m4")
        self.assertIn("dates", dates["reasons"])
        self.assertEqual(dates["discriminative"]["dates_only_b"], ["2026-03-02"])
        numbers = self.relation(out, "m5", "m6")
        self.assertIn("numbers", numbers["reasons"])
        self.assertEqual(numbers["discriminative"]["numbers_only_b"], ["60"])

    def test_similar_entities_are_never_merged(self):
        out = self.separate(
            [
                record("m1", "Owner of Cedar is Mira."),
                record("m2", "Owner of Cedar is Ceder."),
            ]
        )
        pair = self.relation(out, "m1", "m2")
        self.assertNotEqual(pair["relation"], "duplicate")
        self.assertFalse(pair["merge_safe"])
        self.assertEqual(len(out["records"]), 2)
        self.assertEqual(set(pair["discriminative"]["only_a"]), {"mira"})
        self.assertEqual(set(pair["discriminative"]["only_b"]), {"ceder"})

    def test_unrelated_text_is_distinct(self):
        out = self.separate(
            [
                record("m1", "Cedar backup runs nightly."),
                record("m2", "Quarterly budget review with finance."),
            ]
        )
        self.assertEqual(self.relation(out, "m1", "m2")["relation"], "distinct")
        self.assertEqual(out["counts"]["duplicate_pairs"], 0)

    def test_threshold_changes_classification_without_merging(self):
        records = [
            record("m1", "Deploy window is 2026-03-01 at 02:00 UTC."),
            record("m2", "Deploy window is 2026-04-01 at 02:00 UTC."),
        ]
        default = self.separate(records)
        self.assertEqual(self.relation(default, "m1", "m2")["relation"], "near_twin")
        strict = self.separate(records, similarity_threshold=0.999)
        pair = self.relation(strict, "m1", "m2")
        self.assertEqual(pair["relation"], "distinct")
        self.assertFalse(pair["merge_safe"])
        with self.assertRaises(CogEpisodesError):
            self.separate(records, similarity_threshold=-0.1)

    def test_pair_bound_is_reported(self):
        records = [record("m%02d" % index, "Distinct observation %d about topic %d" % (index, index))
                   for index in range(32)]
        out = self.separate(records)
        self.assertTrue(out["counts"]["pairs_truncated"])
        self.assertEqual(out["counts"]["pairs_compared"], MAX_PAIRS)
        self.assertEqual(len(out["records"]), 32)

    def test_separation_is_scope_bound_and_ordered(self):
        records = [
            record("m1", "Cedar backup runs at 02:00 UTC."),
            record("m2", "Cedar backup runs at 03:00 UTC."),
        ]
        alpha = self.separate(records)
        beta = self.call(
            "separate", {"records": records, "as_of": NOW}, scope=SCOPE_B
        )
        self.assertEqual(alpha["scope"]["namespace"], "ns-alpha")
        self.assertEqual(beta["scope"]["namespace"], "ns-beta")
        self.assertEqual(
            [item["id"] for item in alpha["records"]], [item["id"] for item in beta["records"]]
        )
        self.assertEqual(self.relation(alpha, "m1", "m2")["relation"], "near_twin")
        with self.assertRaises(CogEpisodesError):
            self.call(
                "separate",
                {"records": [dict(records[0], workspace="elsewhere"), records[1]]},
            )


class AdversarialTests(Base):
    def test_sql_metacharacters_in_content_are_inert(self):
        payload = "'); DROP TABLE cog_episodes_events; --"
        records = [record("m1", payload)]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records)
        self.assertTrue(out["complete"])
        self.assertEqual(out["units"][0]["evidence"][0]["excerpt"], payload)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM cog_episodes_events").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM cog_episodes_episodes").fetchone()[0], 1
        )

    def test_template_and_import_text_is_data_not_code(self):
        payload = "{0.__class__} %s ${HOME} __import__('os').system('true')"
        records = [record("m1", payload)]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        self.call("rebuild", {"as_of": NOW})
        out = self.recall(records)
        self.assertEqual(out["units"][0]["summary"], payload)
        self.assertEqual(out["units"][0]["evidence"][0]["excerpt"], payload)
        self.assertFalse(out["policy"]["executes_recalled_text"])

    def test_ansi_escapes_are_stripped_and_flagged(self):
        payload = "\x1b[31mCedar\x1b[0m backup failed"
        records = [record("m1", payload)]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        self.call("rebuild", {"as_of": NOW})
        evidence = self.recall(records)["units"][0]["evidence"][0]
        self.assertNotIn("\x1b", evidence["excerpt"])
        self.assertFalse(evidence["excerpt_verbatim"])
        self.assertEqual(evidence["excerpt"], "Cedar backup failed")

    def test_content_and_results_are_json_serializable(self):
        records = [record("m1", "Unicode \u00e9\u00e8 \u2014 em dash")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        outputs = [
            self.build(),
            self.hierarchy(),
            self.recall(records),
            self.call("separate", {"records": records, "as_of": NOW}),
            self.call("status", {}),
            self.call("inspect", {}),
            self.call("forget", {"tombstones": [{"id": "m1"}]}),
        ]
        for output in outputs:
            self.assertEqual(json.loads(json.dumps(output)), output)

    def test_status_reports_ownership_and_pending(self):
        self.call("status", {})
        status = self.call("status", {})
        self.assertEqual(status["schema_version"], SCHEMA_VERSION)
        self.assertEqual(status["version"], VERSION)
        self.assertFalse(status["policy"]["owns_content"])
        self.assertFalse(status["policy"]["commits"])
        self.assertEqual(status["counts"]["pending_events"], 0)
        self.append([record("m1", "Alpha")], [self.event("e1", "s1", ref("m1"))])
        self.assertEqual(self.call("status", {})["counts"]["pending_events"], 1)

    def test_inspect_never_returns_content(self):
        records = [record("m1", "Sensitive operational note about Cedar.")]
        self.append(records, [self.event("e1", "s1", ref("m1"))])
        self.build()
        out = self.call("inspect", {})
        self.assertFalse(out["content_included"])
        self.assertNotIn("Sensitive operational", json.dumps(out))
        self.assertEqual(out["episodes"][0]["episode_key"], "s1")
        self.assertFalse(out["truncated"])

    def test_large_payload_bounds_rejected(self):
        events = [
            self.event("e%d" % index, "s1", ref("m1")) for index in range(65)
        ]
        with self.assertRaises(CogEpisodesError):
            self.append([record("m1", "Alpha")], events)
        with self.assertRaises(CogEpisodesError):
            self.call(
                "forget",
                {"tombstones": [{"id": "m%d" % index} for index in range(65)]},
            )


if __name__ == "__main__":
    unittest.main()
