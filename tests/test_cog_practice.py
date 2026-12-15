"""Synthetic scoped SQLite contract tests for opt-in procedural memory."""

import sqlite3
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from palimpsest.cog_practice import dispatch

SCOPE = ("synthetic", "desk", "operator")
KEY = {"procedure_id": "label-box", "version": "1"}
CONTEXT = {"material": "paper", "lighting": "lamp"}


def record(name, revision="r1", content=None):
    return {"id": name, "revision": revision, "content": content or f"Synthetic {name}"}


def ref(name, revision="r1"):
    return {"id": name, "revision": revision}


def procedure():
    return {
        "refs": [ref("plan")],
        "preconditions": {"material": "paper"},
        "steps": [
            {"id": "prepare", "text": "Prepare a blank label"},
            {"id": "attach", "text": "Apply the label"},
        ],
        "alternatives": [
            {"id": "tie", "steps": [{"id": "loop", "text": "Tie a label on"}]},
        ],
    }


def projection(definition):
    return {**definition, "alternatives": [{**alt, "kind": "hypothetical"}
                                          for alt in definition["alternatives"]]}


class PracticeTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN")
        self.live = [record("plan"), record("fail"), record("pass"), record("retry")]

    def call(self, op, *, scope=SCOPE, **payload):
        return dispatch(self.db, scope, op, payload)

    def put(self, **overrides):
        data = {**KEY, "records": self.live, "procedure": procedure(), **overrides}
        return self.call("put_procedure", **data)

    def get(self, **overrides):
        return self.call("get_procedure", **{**KEY, "records": self.live, **overrides})

    def outcome(self, attempt_id, outcome, **overrides):
        data = {
            "attempt_id": attempt_id, "context": CONTEXT, "branch_id": "primary",
            "outcome": outcome, "refs": [ref(attempt_id)],
            "trace": ["prepare", "attach"] if outcome == "success" else ["prepare"],
        }
        if outcome == "failure":
            data["failure_code"] = "label_tore"
        payload = {**KEY, "records": self.live, "observation": data}
        for field, value in overrides.items():
            (payload if field in ("version", "records") else data)[field] = value
        return self.call("record_outcome", **payload)

    def assess(self, **overrides):
        return self.call("assess", **{**KEY, "records": self.live, "context": CONTEXT, **overrides})

    def trace(self, attempt_id, **overrides):
        return self.call("get_outcome", **{**KEY, "records": self.live, "attempt_id": attempt_id, **overrides})

    def test_scoped_forget_by_source_removes_transitive_dependents_only(self):
        other = (*SCOPE[:2], "other")
        self.put()
        self.put(version="2", procedure={**procedure(), "refs": [ref("fail")]})
        self.put(version="3", procedure={**procedure(), "refs": [ref("pass")]})
        self.put(scope=other)
        self.outcome("fail", "failure")
        self.outcome("pass", "success")
        self.outcome("retry", "success", resolves="fail")
        self.assertEqual(self.trace("retry")["observation"]["resolves"], "fail")
        self.assertEqual(self.trace("retry", scope=other), {"status": "not_found"})
        self.assertEqual(self.call("forget", scope=other, source_id="fail"), {"status": "forgotten"})
        self.assertEqual(self.trace("retry")["status"], "ok")
        self.assertEqual(self.call("forget", source_id="fail", source_revision="r2"), {"status": "forgotten"})
        self.assertEqual(self.trace("retry")["status"], "ok")
        self.assertEqual(self.call("forget", source_id="fail", source_revision="r1"), {"status": "forgotten"})
        self.assertEqual(self.call("forget", source_id="fail"), {"status": "forgotten"})
        self.assertEqual(self.get(version="2"), {"status": "not_found"})
        self.assertEqual(self.get(version="3")["status"], "ok")
        self.assertEqual(self.trace("fail"), {"status": "not_found"})
        self.assertEqual(self.trace("retry"), {"status": "not_found"})
        self.assertEqual(self.trace("pass")["status"], "ok")
        self.assertEqual(self.call("forget", source_id="plan"), {"status": "forgotten"})
        self.assertEqual(self.get(), {"status": "not_found"})
        self.assertEqual(self.get(scope=other)["status"], "ok")
        self.assertEqual(self.put(), {"status": "created"})
        self.assertEqual(self.trace("pass"), {"status": "not_found"})

    def test_forget_version_and_forget_rollback(self):
        self.put()
        self.put(version="2")
        self.outcome("fail", "failure")
        self.db.commit()
        self.assertEqual(self.call("forget", **KEY), {"status": "error", "code": "transaction_required"})
        self.db.execute("BEGIN")
        self.assertEqual(self.call("forget", **KEY, source_id="plan"),
                         {"status": "error", "code": "invalid_input"})
        self.assertEqual(self.call("forget", **KEY), {"status": "forgotten"})
        self.assertEqual(self.get(), {"status": "not_found"})
        self.assertEqual(self.get(version="2")["status"], "ok")
        self.db.rollback()
        self.assertEqual(self.assess()["branches"][0]["retry_warning_count"], 1)

    def test_failed_forget_restores_observations_and_preserves_outer_transaction(self):
        self.put()
        self.outcome("fail", "failure")
        self.db.execute("""
            CREATE TEMP TRIGGER refuse_procedure_delete BEFORE DELETE ON main.cog_practice_procedures
            BEGIN SELECT RAISE(ABORT, 'synthetic delete failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic delete failure"):
            self.call("forget", source_id="plan")
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.trace("fail")["status"], "ok")

    def test_assessment_preview_does_not_truncate_support_or_retry_count(self):
        self.put()
        for index in range(65):
            attempt = f"sample-{index:03}"
            self.live.append(record(attempt))
            self.assertEqual(self.outcome(attempt, "failure"), {"status": "recorded"})
        primary = self.assess()["branches"][0]
        self.assertEqual(primary["score"]["support"], 65)
        self.assertEqual(primary["retry_warning_count"], 65)
        self.assertEqual(len(primary["retry_warnings"]), 64)
        self.assertEqual(len(primary["observations"]), 64)
        omitted = self.trace("sample-064")
        self.assertEqual(omitted["observation"]["refs"], [ref("sample-064")])
        self.assertEqual(self.trace("sample-064", records=self.live[:-1]), {"status": "not_found"})

    def test_persistence_and_caller_commit_on_independent_connections(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            database = Path(folder) / "synthetic.sqlite"
            writer = sqlite3.connect(database)
            reader = sqlite3.connect(database)
            previous, self.db = self.db, writer
            try:
                writer.execute("BEGIN IMMEDIATE")
                self.put()
                self.outcome("fail", "failure")
                self.assertEqual(dispatch(reader, SCOPE, "get_procedure", {**KEY, "records": self.live}),
                                 {"status": "not_found"})
                writer.commit()
                writer.close()
                self.db = reader
                result = self.trace("fail")
                self.assertEqual(result["observation"]["trace"], ["prepare"])
                self.assertFalse(reader.in_transaction)
                reader.execute("BEGIN")
                self.assertEqual(self.call("forget", source_id="fail"), {"status": "forgotten"})
                reader.commit()
                reader.close()
                reader = sqlite3.connect(database)
                self.db = reader
                self.assertEqual(self.trace("fail"), {"status": "not_found"})
            finally:
                self.db = previous
                writer.close()
                reader.close()

    def test_conflicting_outcomes_keep_the_failure_warning_until_explicit_resolution(self):
        self.put()
        self.assertEqual(self.outcome("fail", "failure"), {"status": "recorded"})
        self.assertEqual(self.outcome("pass", "success"), {"status": "recorded"})
        self.assertEqual(self.outcome("pass", "success"), {"status": "unchanged"})
        primary = self.assess()["branches"][0]
        self.assertEqual(primary["score"], {
            "support": 2, "successes": 1, "failures": 1, "success_rate": 0.5, "failure_rate": 0.5,
        })
        self.assertEqual(primary["retry_warnings"], [
            {"attempt_id": "fail", "failure_code": "label_tore"},
        ])
        self.assertEqual(self.outcome("retry", "success", resolves="fail"), {"status": "recorded"})
        self.assertEqual(self.outcome("retry", "success", resolves="fail"), {"status": "unchanged"})
        primary = self.assess()["branches"][0]
        self.assertEqual(primary["retry_warnings"], [])
        self.assertEqual(primary["score"]["failures"], 1)
        self.assertEqual(primary["score"]["support"], 3)
        self.assertEqual(primary["score"]["success_rate"], 2 / 3)
        by_id = {trace["attempt_id"]: trace for trace in primary["observations"]}
        self.assertEqual(by_id["fail"]["trace"], ["prepare"])
        self.assertEqual(by_id["retry"]["resolves"], "fail")
        self.assertTrue(all(trace["kind"] == "observed" for trace in by_id.values()))

    def test_hypothetical_alternative_is_not_promoted_by_a_real_alternative_attempt(self):
        self.put()
        self.assertEqual(self.get()["procedure"]["alternatives"][0]["kind"], "hypothetical")
        alternative = self.assess()["branches"][1]
        self.assertEqual(alternative["kind"], "hypothetical")
        self.assertEqual(alternative["score"]["support"], 0)
        self.assertIsNone(alternative["score"]["success_rate"])
        self.assertEqual(self.outcome("pass", "success", branch_id="tie", trace=["loop"]),
                         {"status": "recorded"})
        result = self.assess()
        self.assertEqual(result["branches"][0]["score"]["support"], 0)
        alt = result["branches"][1]
        self.assertEqual(alt["kind"], "hypothetical")
        self.assertEqual(alt["score"]["support"], 1)
        self.assertEqual(alt["observations"][0]["kind"], "observed")

    def test_counterfactual_trigger_depends_on_matching_live_unresolved_primary_failure(self):
        definition = procedure()
        definition["alternatives"][0]["on_primary_failure"] = ["label_tore"]
        self.assertEqual(self.put(procedure=definition), {"status": "created"})
        self.assertEqual(self.outcome("pass", "failure", branch_id="tie", trace=["loop"]),
                         {"status": "recorded"})
        self.assertEqual(self.assess()["branches"][1]["triggered_by"], [])
        self.assertEqual(self.outcome("fail", "failure"), {"status": "recorded"})
        self.assertEqual(self.assess()["branches"][1]["triggered_by"], ["fail"])
        self.assertEqual(self.assess(context={**CONTEXT, "lighting": "sun"})["branches"][1]["triggered_by"], [])
        self.assertEqual(self.assess(records=[r for r in self.live if r["id"] != "fail"])
                         ["branches"][1]["triggered_by"], [])
        self.assertEqual(self.outcome("retry", "success", resolves="fail"), {"status": "recorded"})
        alt = self.assess()["branches"][1]
        self.assertEqual(alt["triggered_by_count"], 0)
        self.assertEqual(alt["kind"], "hypothetical")

    def test_forget_preserves_literal_unicode_and_sql_punctuation_in_source_ids(self):
        ident = "🧪' OR 1=1 --"
        self.live.append(record(ident))
        self.assertEqual(self.put(procedure={**procedure(), "refs": [ref(ident)]}), {"status": "created"})
        self.assertEqual(self.put(version="2"), {"status": "created"})
        self.assertEqual(self.call("forget", source_id=ident), {"status": "forgotten"})
        self.assertEqual(self.get(), {"status": "not_found"})
        self.assertEqual(self.get(version="2")["status"], "ok")

    def test_context_version_and_preconditions_are_exact(self):
        self.put()
        self.put(version="2")
        self.assertEqual(self.outcome("fail", "failure"), {"status": "recorded"})
        self.assertEqual(self.assess(context=dict(reversed(CONTEXT.items())))["branches"][0]
                         ["score"]["support"], 1)
        for kwargs, preconditions_met in [({"version": "2"}, True),
                                         ({"context": {**CONTEXT, "lighting": "sun"}}, True),
                                         ({"context": {**CONTEXT, "batch": "second"}}, True),
                                         ({"context": {**CONTEXT, "material": "metal"}}, False)]:
            with self.subTest(kwargs=kwargs):
                data = self.assess(**kwargs)
                self.assertIs(data["preconditions_met"], preconditions_met)
                self.assertEqual(data["branches"][0]["score"]["support"], 0)
                self.assertEqual(data["branches"][0]["retry_warnings"], [])
        self.assertEqual(self.outcome("pass", "success", context={"material": "metal"}),
                         {"status": "error", "code": "preconditions_not_met"})
        self.assertEqual(self.outcome("fail", "success", version="2"), {"status": "recorded"})

    def test_invalid_steps_branch_and_resolution_are_refused(self):
        self.put()
        self.put(version="2")
        self.assertEqual(self.outcome("fail", "failure"), {"status": "recorded"})
        for trace in [[], ["prepare"], ["attach", "prepare"], ["prepare", "attach", "extra"]]:
            self.assertEqual(self.outcome("pass", "success", trace=trace),
                             {"status": "error", "code": "invalid_trace"})
        self.assertEqual(self.outcome("pass", "failure", trace=["attach"]),
                         {"status": "error", "code": "invalid_trace"})
        self.assertEqual(self.outcome("pass", "success", branch_id="missing"),
                         {"status": "error", "code": "invalid_trace"})
        for changes in [{"resolves": "not-seen"}, {"resolves": "fail", "version": "2"},
                        {"resolves": "fail", "context": {**CONTEXT, "lighting": "sun"}},
                        {"resolves": "fail", "branch_id": "tie", "trace": ["loop"]}]:
            with self.subTest(changes=changes):
                self.assertEqual(self.outcome("pass", "success", **changes), {"status": "not_found"})
        self.assertEqual(self.outcome("pass", "failure", resolves="fail"),
                         {"status": "error", "code": "invalid_input"})
        self.assertEqual(self.outcome("pass", "success"), {"status": "recorded"})
        self.assertEqual(self.outcome("retry", "success", resolves="pass"), {"status": "not_found"})
        self.assertEqual(self.outcome("pass", "failure"), {"status": "error", "code": "conflict"})

    def test_stale_outcome_and_resolution_are_not_scored_or_replayed(self):
        self.put()
        self.outcome("fail", "failure")
        self.outcome("pass", "success")
        self.outcome("retry", "success", resolves="fail")
        live_fail = [row for row in self.live if row["id"] != "retry"]
        primary = self.assess(records=live_fail)["branches"][0]
        self.assertEqual(primary["score"]["support"], 2)
        self.assertEqual(len(primary["retry_warnings"]), 1)
        for replacement in ([], [record("fail", "r2")], [record("fail", content="Corrected")]):
            incomplete = [row for row in self.live if row["id"] != "fail"] + replacement
            primary = self.assess(records=incomplete)["branches"][0]
            self.assertEqual(primary["score"]["support"], 1)
            self.assertEqual(primary["retry_warnings"], [])
            self.assertEqual([o["attempt_id"] for o in primary["observations"]], ["pass"])
            self.assertEqual(self.trace("retry", records=incomplete), {"status": "not_found"})
            self.assertEqual(self.trace("pass", records=incomplete)["status"], "ok")
            self.assertEqual(self.outcome("retry", "success", resolves="fail", records=incomplete),
                             {"status": "not_found"})
            self.assertEqual(self.outcome("fail", "failure", refs=[ref("pass")], records=incomplete),
                             {"status": "not_found"})
        self.assertEqual(self.assess(records=[record("plan", "r2")]), {"status": "not_found"})

    def test_versioned_procedure_is_immutable_and_idempotent(self):
        self.assertEqual(self.get(), {"status": "not_found"})
        self.assertEqual(self.put(), {"status": "created"})
        self.assertEqual(self.put(), {"status": "unchanged"})
        changed = procedure()
        changed["steps"].reverse()
        self.assertEqual(self.put(procedure=changed), {"status": "error", "code": "conflict"})
        self.assertEqual(self.put(procedure=changed, version="2"), {"status": "created"})
        self.assertEqual(self.get()["procedure"], projection(procedure()))
        self.assertEqual(self.get(version="2")["procedure"], projection(changed))

    def test_procedure_requires_exact_live_evidence_on_insert_replay_and_read(self):
        self.assertEqual(self.put(records=[record("plan", "r2")]), {"status": "not_found"})
        self.assertEqual(self.put(), {"status": "created"})
        for evidence in [[], [record("plan", "r2")], [record("plan", content="Changed")]]:
            with self.subTest(evidence=evidence):
                self.assertEqual(self.get(records=evidence), {"status": "not_found"})
                self.assertEqual(self.put(records=evidence), {"status": "not_found"})
        self.assertEqual(self.get()["status"], "ok")

    def test_scope_isolation_for_each_key_component(self):
        self.assertEqual(self.put(), {"status": "created"})
        for other in [("other", *SCOPE[1:]), (SCOPE[0], "other", SCOPE[2]), (*SCOPE[:2], "other")]:
            with self.subTest(other=other):
                self.assertEqual(self.get(scope=other), {"status": "not_found"})
                self.assertEqual(self.put(scope=other), {"status": "created"})
                self.assertEqual(self.get(scope=other)["procedure"], projection(procedure()))
        self.assertEqual(self.get()["status"], "ok")

    def test_malformed_records_are_not_accepted_or_used(self):
        for bad in [[record("plan"), record("plan", "r2")], [ref("plan")],
                    [{**record("plan"), "scope": ["other"]}],
                    [{**record("plan"), "content": "\ud800"}]]:
            with self.subTest(records=bad):
                self.assertEqual(self.put(records=bad), {"status": "error", "code": "invalid_input"})
        self.assertEqual(self.get(), {"status": "not_found"})
        self.assertEqual(self.put(), {"status": "created"})

    def test_procedure_ref_and_step_shapes_are_strict(self):
        for field, value in [("refs", []), ("refs", [ref("plan"), ref("plan")]),
                             ("refs", [{**ref("plan"), "content": "not a ref"}]),
                             ("steps", [procedure()["steps"][0]] * 2),
                             ("alternatives", [{"id": "primary", "steps": procedure()["steps"]}]),
                             ("preconditions", {"material": True})]:
            with self.subTest(field=field, value=value):
                bad = deepcopy(procedure())
                bad[field] = value
                self.assertEqual(self.put(procedure=bad), {"status": "error", "code": "invalid_input"})
        self.assertEqual(self.put(), {"status": "created"})

    def test_schema_initialization_and_writes_belong_to_caller_transaction(self):
        self.db.rollback()
        self.assertEqual(self.get(), {"status": "not_found"})
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.put(), {"status": "error", "code": "transaction_required"})
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_schema").fetchall(), [])
        self.db.execute("BEGIN")
        self.assertEqual(self.put(), {"status": "created"})
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_schema").fetchall(), [])
        self.assertEqual(self.get(), {"status": "not_found"})
