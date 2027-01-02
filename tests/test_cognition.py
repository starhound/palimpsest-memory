import json
import os
from pathlib import Path
import tempfile
import unittest

from palimpsest import cognition as c
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store


class Integration(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        from palimpsest import cog_episodes

        fixed = cog_episodes._as_of({"as_of": "2026-03-10T00:00:00Z"})
        clock = patch.object(cog_episodes, "_as_of", return_value=fixed)
        clock.start()
        self.addCleanup(clock.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "store.db", "demo", "desk")
        self.ids = [
            self.store.remember(f"Paper label release version {i}.", "user")["id"]
            for i in (1, 2)
        ]
        for ident in self.ids:
            self.store.provenance_repair(ident, source_ref="tests/test_cognition.py")
        self.registry = CredentialRegistry(self.store)
        self.actor = self.registry.provision("one", "test", "desk")
        self.source = c.Native(self.store, self.actor["token"])
        self.folder = self.root / "private"
        self.open()

    def open(self):
        self.db = c.sidecar(self.folder)
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN IMMEDIATE")

    def call(self, op, **args):
        return c.run(self.db, self.source, op, args, confirm=True, session="one")

    def bind(self):
        self.refs = self.call("bind", ids=self.ids)["refs"]
        self.assertEqual([r["id"] for r in self.refs], self.ids)

    def test_native_boundaries_rollback_reopen(self):
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.folder / "cognition.db").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            self.call("bind", ids=self.ids, records=[])
        with self.assertRaises(PermissionError):
            c.run(self.db, self.source, "bind", {"ids": self.ids})
        self.bind()
        self.db.rollback()
        with self.assertRaises(ValueError):
            self.call("refs")
        self.db.close()
        self.open()
        with self.assertRaises(ValueError):
            self.call("refs")
        self.bind()
        self.db.commit()
        self.db.close()
        self.open()
        self.assertEqual(self.call("refs")["refs"], self.refs)
        self.store.forget(self.ids[0])
        self.assertEqual(self.call("refs"), {"status": "unavailable"})
        self.assertEqual(self.call("forget"), {"status": "forgotten"})
        self.assertFalse(
            self.db.execute(
                "SELECT name FROM sqlite_master WHERE name GLOB 'cog_*'"
            ).fetchall()
        )

    def test_rollback_restores_full_set_after_forget(self):
        self.prepare()
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self.call("forget")
        self.db.rollback()
        self.db.close()
        self.open()
        self.assertEqual(
            self.call("prefetch", source=self.refs[0])["refs"], self.refs[1:]
        )
        self.assertEqual(len(self.call("episodes.recall")["units"]), 2)
        self.assertEqual(
            self.call("practice.assess", **self.plan, context={})["branches"][0][
                "retry_warning_count"
            ],
            1,
        )

    def test_scope_and_revocation(self):
        private = self.store.remember(
            "Owner only",
            "user",
            visibility="private",
            owner_agent="two",
            owner_deployment="test",
        )
        self.store.provenance_repair(
            private["id"], source_ref="tests/test_cognition.py"
        )
        self.assertEqual(
            self.call("bind", ids=[private["id"]]), {"status": "unavailable"}
        )
        self.bind()
        other = self.registry.provision("two", "test", "desk")
        with self.assertRaises(PermissionError):
            c.run(self.db, c.Native(self.store, other["token"]), "refs", {})
        admin = self.registry.provision("root", "test", "desk", "admin")
        self.registry.revoke(
            self.actor["credential_id"],
            actor=self.registry.authenticate(admin["token"]),
        )
        self.assertEqual(self.call("refs"), {"status": "unavailable"})

    def prepare(self, control=False, mixed=False):
        self.bind()
        a, b = self.refs
        self.at = "2025-01-01T00:00:00Z"
        self.call("timeline.put", key="release", ref=a, valid_from=self.at)
        self.call(
            "episodes.event_append",
            events=[
                dict(
                    episode_key="paper",
                    project_key="labels",
                    occurred_at=self.at,
                    ref=a,
                )
            ],
        )
        self.call("episodes.rebuild")
        self.plan = dict(procedure_id="label", version="v1")
        step = dict(id="fold", text="Fold label")
        proc = dict(
            refs=[a],
            steps=[step],
            preconditions={},
            alternatives=[dict(id="tie", steps=[step], on_primary_failure=["torn"])],
        )
        self.assertEqual(
            self.call("practice.put_procedure", **self.plan, procedure=proc)["status"],
            "created",
        )
        if mixed:
            success = dict(
                attempt_id="live",
                context={},
                branch_id="primary",
                trace=["fold"],
                outcome="success",
                refs=[a],
            )
            self.assertEqual(
                self.call("practice.record_outcome", **self.plan, observation=success)[
                    "status"
                ],
                "recorded",
            )
        if control:
            self.live_only = self.call("practice.assess", **self.plan, context={})
        obs = dict(
            attempt_id="first",
            context={},
            branch_id="primary",
            trace=["fold"],
            outcome="failure",
            failure_code="torn",
            refs=[b],
        )
        self.assertEqual(
            self.call("practice.record_outcome", **self.plan, observation=obs)[
                "status"
            ],
            "recorded",
        )
        for event in ["move1", "move2"]:
            self.call("transition", event_id=event, source=a, target=b)

    def test_recall_and_learning(self):
        self.prepare()
        a, b = self.refs
        self.assertEqual(
            self.call("timeline.query", valid_at=self.at)["facts"][0]["value"], a
        )
        units = self.call("episodes.recall")["units"]
        self.assertEqual({u["level"] for u in units}, {"episode", "project"})
        self.assertIn("Paper label", units[0]["summary"])
        pair = self.call("episodes.separate")["pairs"][0]
        self.assertEqual(pair["relation"], "near_twin")
        self.assertIn("numbers", pair["reasons"])
        self.assertFalse(pair["merge_safe"])
        branches = self.call("practice.assess", **self.plan, context={})["branches"]
        self.assertEqual(branches[0]["score"]["failures"], 1)
        self.assertEqual(branches[1]["triggered_by"], ["first"])
        self.assertEqual(self.call("prefetch", source=a)["refs"], [b])
        self.assertFalse(
            c.run(self.db, self.source, "prefetch", {"source": a}, session="other")[
                "refs"
            ]
        )
        request = dict(
            query="paper",
            valid_at=self.at,
            plan=dict(**self.plan, context={}),
            max_routes=4,
        )
        route = self.call("retrieve", **request)
        self.assertEqual(
            set(route["routes"]), {"episodes", "temporal", "practice", "lexical"}
        )
        self.assertTrue(all(route["evidence"].values()))
        self.assertEqual(route["refs"][0], a)
        self.assertEqual(route["items"][0]["content"], "Paper label release version 1.")
        request["max_routes"] = 1
        self.assertEqual(self.call("retrieve", **request)["routes"], ["lexical"])
        with self.assertRaises(ValueError):
            self.call(
                "feedback",
                query="paper",
                channel="episodes",
                ref=b,
                helpful=True,
                event_id="fake",
            )
        self.call(
            "feedback",
            query="paper",
            channel="episodes",
            ref=a,
            helpful=True,
            event_id="vote",
        )
        self.assertEqual(self.call("retrieve", **request)["routes"], ["episodes"])
        self.call("undo", event_id="vote")
        self.assertEqual(self.call("retrieve", **request)["routes"], ["lexical"])
        self.db.commit()
        self.db.close()
        self.open()
        self.assertEqual(self.call("prefetch", source=a)["refs"], [b])
        self.call("forget")
        self.bind()
        self.assertFalse(self.call("prefetch", source=a)["refs"])
        self.assertFalse(self.call("episodes.recall")["units"])

    def revoke_after_candidates(self, op, **data):
        from unittest.mock import patch

        real = c._apply

        def revoke(*args):
            result = real(*args)
            self.assertIn(self.ids[0], json.dumps(result))
            self.store.forget(self.ids[0])
            return result

        with patch.object(c, "_apply", revoke):
            self.assertEqual(self.call(op, **data), {"status": "unavailable"})
        self.assertEqual(self.call("refs"), {"status": "unavailable"})

    def check_outcome_race(self, mixed):
        from unittest.mock import patch

        self.prepare(control=True, mixed=mixed)
        request = dict(**self.plan, context={})
        self.assertEqual(self.live_only["branches"][0]["score"]["support"], int(mixed))
        original = c._apply
        candidates = []

        def change(*args):
            value = original(*args)
            if not candidates:
                candidates.append(value)
                self.assertEqual(value["branches"][0]["retry_warning_count"], 1)
                self.assertEqual(value["branches"][1]["triggered_by"], ["first"])
                self.store.forget(self.ids[1])
            return value

        with patch.object(c, "_apply", change):
            final = self.call("practice.assess", **request)
        self.assertTrue(candidates)
        self.assertEqual(final, self.live_only)
        self.assertEqual(final["branches"][0]["retry_warnings"], [])
        self.assertEqual(final["branches"][0]["score"]["failures"], 0)
        self.assertEqual(final["branches"][1]["triggered_by_count"], 0)
        self.assertNotIn(self.ids[1], json.dumps(final))
        self.assertEqual(self.call("practice.assess", **request), self.live_only)

    def test_revoked_only_failure(self):
        self.check_outcome_race(False)

    def test_mixed_live_only_control(self):
        self.check_outcome_race(True)

    def test_practice_rank_withheld_on_revocation(self):
        from unittest.mock import patch

        self.prepare()
        original = c._apply

        def change(*args):
            value = original(*args)
            self.assertIn(self.refs[1], value["evidence"]["practice"])
            self.store.forget(self.ids[1])
            return value

        with patch.object(c, "_apply", change):
            self.assertEqual(
                self.call(
                    "retrieve", query="paper", plan=dict(**self.plan, context={})
                ),
                {"status": "unavailable"},
            )

    def check_index(self, ids):
        from palimpsest import cog_token

        self.db.commit()
        self.db.close()
        self.open()
        for table in (cog_token.TABLE_DOC, cog_token.TABLE_VEC):
            rows = self.db.execute(f"SELECT doc_id FROM {table}")
            self.assertCountEqual([row[0] for row in rows], ids)

    def late_change(self, op, request, control, hidden):
        from unittest.mock import patch

        original = c._apply
        candidates = []

        def change(*args):
            result = original(*args)
            if not candidates:
                self.assertIn(hidden["id"], json.dumps(result))
                candidates.append(result)
                self.store.forget(hidden["id"])
            result["unknown_diagnostic"] = hidden
            for unit in result.get("units", []):
                unit["unknown_diagnostic"] = hidden
                for child in unit.get("episodes", []) + unit.get("evidence", []):
                    child["unknown_diagnostic"] = hidden
            for hit in result.get("results", []):
                hit["unknown_diagnostic"] = hidden
                hit["matches"][0]["unknown_diagnostic"] = hidden
            return result

        with patch.object(c, "_apply", change):
            final = self.call(op, **request)
        self.assertTrue(candidates)
        blob = json.dumps(final, sort_keys=True)
        for value in hidden.values():
            self.assertNotIn(value, blob)
        self.assertEqual(blob, json.dumps(control, sort_keys=True))
        self.assertEqual(self.call(op, **request), control)

    def test_last_moment_summary_revocation(self):
        self.bind()
        control = self.call("episodes.recall")
        self.call(
            "episodes.event_append",
            events=[
                dict(
                    episode_key="secret",
                    project_key="hidden",
                    occurred_at="2025-01-01T00:00:00Z",
                    ref=self.refs[0],
                )
            ],
        )
        self.call("episodes.rebuild")
        self.late_change("episodes.recall", {}, control, self.refs[0])
        self.assertEqual(control, {"units": []})

    def test_hidden_first_episode_and_project_do_not_consume_limits(self):
        self.prepare()
        request = dict(limit=1, project_limit=1)
        control = self.call("episodes.recall", **request)
        self.assertEqual(len(control["units"]), 2)
        self.call(
            "episodes.event_append",
            events=[
                dict(
                    episode_key="secret",
                    project_key="hidden",
                    occurred_at="2025-02-01T00:00:00Z",
                    ref=self.refs[1],
                )
            ],
        )
        self.call("episodes.rebuild")
        self.assertEqual(
            [u["citations"] for u in self.call("episodes.recall", **request)["units"]],
            [[self.refs[1]], [self.refs[1]]],
        )
        self.late_change("episodes.recall", request, control, self.refs[1])
        self.assertEqual(set(control), {"units"})

    def test_inaccessible_tail_taints_whole_summary(self):
        self.prepare()
        self.call(
            "episodes.event_append",
            events=[
                dict(
                    episode_key="paper",
                    project_key="labels",
                    occurred_at="2025-02-01T00:00:00Z",
                    ref=self.refs[1],
                )
            ],
        )
        self.call("episodes.rebuild")
        self.assertEqual(
            len(self.call("episodes.recall", events_per_unit=1)["units"]), 2
        )
        self.store.forget(self.ids[1])
        self.assertEqual(self.call("episodes.recall", events_per_unit=1), {"units": []})

    def test_last_moment_route_revocation(self):
        self.prepare()
        self.revoke_after_candidates("retrieve", query="paper")

    def test_last_moment_prefetch_revocation(self):
        self.prepare()
        a, b = self.refs
        for event in ["back1", "back2"]:
            self.call("transition", event_id=event, source=b, target=a)
        self.revoke_after_candidates("prefetch", source=b)
        self.assertEqual(self.call("prefetch", source=b), {"status": "unavailable"})

    @unittest.skipUnless(os.getenv("COG_TOKEN_REQUIRE_REAL"), "pinned model opt-in")
    def test_real_tokens(self):
        self.prepare()
        result = self.call("token.index")
        self.assertEqual(len(result["indexed"]), 2)
        route = self.call(
            "retrieve",
            query="similar paper",
            semantic=True,
            max_routes=1,
            timeout_ms=10000,
        )
        self.assertEqual(route["routes"], ["semantic"])
        self.assertEqual(route["refs"], [])
        route = self.call(
            "retrieve", query="similar paper label release version 1.",
            semantic=True, max_routes=1, timeout_ms=10000,
        )
        self.assertEqual(route["routes"], ["semantic"])
        self.assertEqual(len(route["refs"]), 2)
        search = self.call("token.search", query="paper", explain=True)
        self.assertTrue(search["results"][0]["matches"])
        request = dict(query="Paper label release version 1.", k=1, explain=True)
        winner = self.call("token.search", **request)["results"][0]
        self.assertEqual(winner["ref"], self.refs[0])
        with c.sidecar(self.root / "control") as other:
            self.addCleanup(other.close)
            other.execute("BEGIN IMMEDIATE")
            c.run(other, self.source, "bind", {"ids": self.ids[1:]}, confirm=True)
            c.run(other, self.source, "token.index", {}, confirm=True)
            control = c.run(other, self.source, "token.search", request)
        self.assertEqual(control["results"][0]["ref"], self.refs[1])
        self.assertLess(control["results"][0]["score"], winner["score"])
        self.late_change("token.search", request, control, self.refs[0])
        self.assertEqual(set(control), {"results"})
        self.check_index(self.ids[1:])
        self.store.correct(self.ids[1], "Different text", "user")
        self.assertEqual(self.call("token.search", **request), {"results": []})
        self.check_index([])
        self.call("forget")
        self.assertFalse(
            self.db.execute(
                "SELECT name FROM sqlite_master WHERE name GLOB 'cog_*'"
            ).fetchall()
        )

    @unittest.skipUnless(os.getenv("COG_TOKEN_REQUIRE_REAL"), "pinned model opt-in")
    def test_real_nonlexical_discovery_through_product(self):
        texts = ["The ferry to Karsund leaves at dawn from pier four."] + [
            f"Quarterly report {i} covers revenue code {i}." for i in range(12)
        ]
        ids = [self.store.remember(t, "user")["id"] for t in texts]
        for ident in ids:
            self.store.provenance_repair(ident, source_ref="tests/test_cognition.py")
        self.ids = ids
        self.bind()
        index = self.call("token.index", semantic=True)
        self.assertEqual(len(index["indexed"]), len(texts))
        query = "Boat departure early morning island"
        plain = self.call("token.search", query=query)
        self.assertNotIn(self.refs[0], [r["ref"] for r in plain["results"]])
        found = self.call("token.search", query=query, semantic=True)
        self.assertEqual(found["results"][0]["ref"], self.refs[0])
        self.assertIn("semantic_cos", found["results"][0])
        gated = self.call("token.search", query=query, semantic=True, abstain=True)
        self.assertEqual(set(gated), {"results", "abstained"})
        with self.assertRaises(ValueError):
            self.call("token.search", query=query, abstain=True)
        # Correcting the source revokes the old revision: it is never returned and the
        # derived summary is retired in the caller's transaction.
        self.store.correct(ids[0], "Cancelled.", "user")
        after = self.call("token.search", query=query, semantic=True)
        self.assertNotIn(self.refs[0], [r["ref"] for r in after.get("results", [])])

    def test_explicit_candidates_cannot_bypass_abstention(self):
        self.bind()
        with self.assertRaisesRegex(ValueError, "candidates"):
            self.call("token.search", query="paper", candidates=self.refs,
                      semantic=True, abstain=True)

    def test_partial_snapshot_retires_shared_semantic_derivatives(self):
        from unittest.mock import patch

        from palimpsest import cog_token

        self.bind()
        with patch.object(cog_token, "get_encoder", return_value=cog_token.HashContextEncoder()):
            self.call("token.index", semantic=True)
            request = dict(query="paper label release", semantic=True)
            self.assertIn("semantic_cos", self.call("token.search", **request)["results"][0])
            self.store.forget(self.ids[0])
            result = self.call("token.search", **request)
            self.assertEqual(result, self.call("token.search", query=request["query"]))
            self.assertEqual(result["results"][0]["ref"], self.refs[1])
            self.assertEqual(self.db.execute("SELECT count(*) FROM cog_token_semmeta").fetchone()[0], 0)
            self.assertEqual(self.db.execute("SELECT count(*) FROM cog_token_sem").fetchone()[0], 0)
            self.assertEqual(self.call("token.search", abstain=True, **request)["results"], [])

    def test_semantic_route_abstains_on_weak_overlap(self):
        from unittest.mock import patch

        from palimpsest import cog_token

        self.bind()
        with patch.object(cog_token, "get_encoder", return_value=cog_token.HashContextEncoder()):
            self.call("token.index")
            weak = "similar paper submarine volcano glacier"
            self.assertTrue(self.call("token.search", query=weak)["results"])
            options = dict(semantic=True, max_routes=1, timeout_ms=10000)
            strong = self.call("retrieve", query="similar paper label release version 1", **options)
            self.assertIn(self.refs[0], strong["evidence"]["semantic"])
            result = self.call("retrieve", query=weak, **options)
            self.assertEqual(result["routes"], ["semantic"])
            self.assertEqual(result["refs"], [])

    def check_shadow(self, late):
        from unittest.mock import patch

        from palimpsest import cog_token

        hidden = []
        for i in range(10):
            ident = self.store.remember(f"Paper quartz archive {i}", "user")["id"]
            self.store.provenance_repair(ident, source_ref="tests/test_cognition.py")
            hidden.append(ident)
        visible = self.ids[:1]
        self.ids = hidden + visible
        self.bind()
        request = dict(query="paper quartz archive", explain=True)
        with patch.object(cog_token, "get_encoder", return_value=cog_token.HashContextEncoder()):
            self.call("token.index")
            with c.sidecar(self.root / "control") as other:
                self.addCleanup(other.close)
                other.execute("BEGIN IMMEDIATE")
                c.run(other, self.source, "bind", {"ids": visible}, confirm=True)
                c.run(other, self.source, "token.index", {}, confirm=True)
                control = c.run(other, self.source, "token.search", request)
            self.assertEqual([h["ref"] for h in control["results"]], self.refs[-1:])
            positive = self.call("token.search", **request)
            self.assertEqual(len(positive["results"]), 5)
            self.assertNotIn(self.refs[-1], [h["ref"] for h in positive["results"]])
            self.db.execute("SAVEPOINT before_search")
            for ident in (hidden[:-1] if late else hidden):
                self.store.forget(ident)
            if late:
                self.late_change("token.search", request, control, self.refs[9])
            else:
                self.assertEqual(self.call("token.search", **request), control)
            self.db.execute("ROLLBACK TO before_search")
            # Rollback restores postings, never source access.
            rows = self.db.execute(f"SELECT COUNT(*) FROM {cog_token.TABLE_DOC}")
            self.assertEqual(rows.fetchone()[0], 11)
            self.assertEqual(self.call("token.search", **request), control)
            self.check_index(visible)

    def test_revoked_postings_before_search(self):
        self.check_shadow(False)

    def test_revoked_postings_during_search(self):
        self.check_shadow(True)

    def test_cache_cleanup_is_atomic_even_on_strict_refusal(self):
        from palimpsest import cog_token
        from unittest.mock import patch
        import sqlite3

        self.bind()
        with patch.object(
            cog_token, "get_encoder", return_value=cog_token.HashContextEncoder()
        ):
            self.call("token.index")
        self.check_index(self.ids)
        self.store.forget(self.ids[0])
        self.db.execute(f"""CREATE TEMP TRIGGER reject_cleanup BEFORE DELETE ON {cog_token.TABLE_VEC}
                            BEGIN SELECT RAISE(ABORT,'busy'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.call("refs")
        self.check_index(self.ids)
        self.assertEqual(self.call("refs"), {"status": "unavailable"})
        self.check_index(self.ids[1:])

    def test_same_candidate_across_inaccessible_states(self):
        from palimpsest import cog_token
        from unittest.mock import patch

        # Offline exercises the same index, search and cleanup path; the real
        # model test separately checks the order of the two ranked hits.
        if not os.getenv("COG_TOKEN_REQUIRE_REAL"):
            encoder = patch.object(
                cog_token, "get_encoder", return_value=cog_token.HashContextEncoder()
            )
            encoder.start()
            self.addCleanup(encoder.stop)
        self.prepare()
        self.call("token.index")
        request = dict(query="paper", candidates=self.refs[:1], explain=True, k=1)
        self.assertEqual(
            self.call("token.search", **request)["results"][0]["ref"], self.refs[0]
        )
        self.check_index(self.ids)
        responses = []
        for state in (
            "foreign",
            "private",
            "expired",
            "revoked-expired",
            "revoked-deleted",
            "absent",
        ):
            with self.subTest(state=state):
                with self.store.transaction() as db:
                    if state == "absent":
                        db.execute("DELETE FROM memories WHERE id=?", (self.ids[0],))
                    else:
                        private = state == "private" or state.startswith("revoked")
                        status = (
                            "deleted"
                            if state.endswith("deleted")
                            else "expired"
                            if state.endswith("expired")
                            else "active"
                        )
                        db.execute(
                            """UPDATE memories SET workspace=?,visibility=?,owner_agent=?,
                            owner_deployment=?,status=? WHERE id=?""",
                            (
                                "other" if state == "foreign" else "desk",
                                "private" if private else "workspace",
                                "other" if private else None,
                                "test" if private else None,
                                status,
                                self.ids[0],
                            ),
                        )
                self.assertFalse(self.source.snapshot(self.ids[:1], partial=True)[1])
                result = [
                    self.call("token.search", **request),
                    self.call("episodes.recall"),
                ]
                responses.append(json.dumps(result, sort_keys=True))
                self.assertEqual(result, [{"results": []}, {"units": []}])
                # Restore the same two indexed rows before varying only source state.
                self.db.rollback()
                self.db.execute("BEGIN IMMEDIATE")
        self.assertEqual(len(set(responses)), 1)
        self.assertEqual(self.call("refs"), {"status": "unavailable"})
        self.check_index(self.ids[1:])

    def test_unverified_is_not_evidence(self):
        legacy = self.store.remember("Not verified", "user")
        self.assertEqual(
            self.call("bind", ids=[legacy["id"]]), {"status": "unavailable"}
        )

    def test_low_support_is_not_evidence(self):
        self.bind()
        with self.store.transaction() as db:
            db.execute("UPDATE memories SET support_score=0 WHERE id=?", (self.ids[0],))
        self.assertEqual(self.call("refs"), {"status": "unavailable"})

    def test_native_consent_and_no_override(self):
        from palimpsest import capture_consent

        capture_consent.initialize(self.store)
        self.bind()
        capture_consent.set_policy(
            self.store,
            "paused",
            [],
            "durable",
            "retain",
            "manual",
            0,
            principal=self.registry.authenticate(self.actor["token"]),
        )
        self.assertEqual(self.call("refs"), {"status": "unavailable"})
        self.assertEqual(self.call("forget"), {"status": "forgotten"})

    def test_authority(self):
        from email.message import Message
        from io import BytesIO
        from unittest.mock import patch
        from urllib.response import addinfourl
        from starlette.testclient import TestClient
        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        authority = OpenSearchAuthority(
            OpenSearchFixture(), Embeddings(), "demo", "desk"
        )
        authority.initialize()
        self.ids = [
            authority.remember(f"Paper label release version {i}.", "user")["id"]
            for i in (1, 2)
        ]
        future = authority.remember("Not yet", "user", t_valid="2099-01-01T00:00:00Z")[
            "id"
        ]
        read, write = "r" * 32, "w" * 32
        app = create_authority_app(
            authority,
            AuthorityCredentials(read, write, "desk"),
            enable_exact_revision_metadata=True,
        )
        url = "http://127.0.0.1:15301/mcp"
        calls = set()
        with TestClient(app, base_url=url, client=("127.0.0.1", 12345)) as transport:

            def local(request, *, timeout):
                calls.add(json.loads(request.data)["params"]["name"])
                response = transport.post(
                    request.full_url,
                    headers=dict(request.header_items()),
                    content=request.data,
                )
                headers = Message()
                headers["Content-Type"] = response.headers["content-type"]
                return addinfourl(
                    BytesIO(response.content), headers, url, response.status_code
                )

            for token, workspace in [(write, "desk"), (read, "wrong"), (read, "desk")]:
                self.source = c.Authority(url, "demo", workspace, token)
                with patch.object(
                    self.source._client._opener, "open", side_effect=local
                ):
                    if token != read or workspace != "desk":
                        self.assertEqual(
                            self.call("bind", ids=self.ids), {"status": "unavailable"}
                        )
                        continue
                    self.assertEqual(
                        self.call("bind", ids=[future]), {"status": "unavailable"}
                    )
                    self.prepare()
                    self.assertEqual(
                        self.call("prefetch", source=self.refs[0])["refs"],
                        [self.refs[1]],
                    )
                    self.assertEqual(len(self.call("episodes.recall")["units"]), 2)
                    self.assertEqual(len(self.call("episodes.separate")["pairs"]), 1)
                    self.assertEqual(
                        self.call("practice.assess", **self.plan, context={})[
                            "branches"
                        ][1]["triggered_by"],
                        ["first"],
                    )
                    route = self.call(
                        "retrieve", query="latest paper", valid_at=self.at, max_routes=1
                    )
                    self.assertEqual(route["refs"], [self.refs[0]])
                    self.call(
                        "feedback",
                        query="paper",
                        channel="episodes",
                        ref=self.refs[0],
                        helpful=True,
                        event_id="vote",
                    )
                    self.assertEqual(
                        self.call("retrieve", query="paper", max_routes=1)["routes"],
                        ["episodes"],
                    )
                    if os.getenv("COG_TOKEN_REQUIRE_REAL"):
                        self.assertEqual(len(self.call("token.index")["indexed"]), 2)
                        self.assertEqual(
                            len(
                                self.call(
                                    "retrieve",
                                    semantic=True,
                                    query="similar paper label release version 1.",
                                    max_routes=1,
                                )["refs"]
                            ),
                            2,
                        )
                    # A malformed error is not an authoritative miss, even
                    # when its scope fields differ from the requested scope.
                    with patch.object(
                        self.source._client,
                        "inspect",
                        return_value={"status": "error", "workspace": None},
                    ):
                        self.assertEqual(
                            self.call("episodes.recall"), {"status": "unavailable"}
                        )
                    original = c._apply

                    def change(*args, original=original):
                        candidate = original(*args)
                        self.assertTrue(candidate["items"])
                        authority.correct(self.ids[0], "Updated", "user", 1)
                        return candidate

                    with patch.object(c, "_apply", change):
                        self.assertEqual(
                            self.call("retrieve", query="paper"),
                            {"status": "unavailable"},
                        )
                    self.assertEqual(self.call("refs"), {"status": "unavailable"})
                    if os.getenv("COG_TOKEN_REQUIRE_REAL"):
                        self.check_index(self.ids[1:])
                        request = dict(query="paper", explain=True)
                        result = self.call("token.search", **request)
                        self.assertEqual(
                            [hit["ref"] for hit in result["results"]], self.refs[1:]
                        )
                        with patch.object(
                            self.source._client,
                            "inspect",
                            side_effect=c.AuthorityClientError("offline"),
                        ):
                            self.assertEqual(
                                self.call("token.search", **request),
                                {"status": "unavailable"},
                            )
                        self.check_index(self.ids[1:])
                        authority.forget(self.ids[1], 1)
                        # An inspect refusal alone is not proof of deletion.
                        client = self.source._client
                        rpc = client.call
                        probe = {"id": self.ids[1], "retention_only": True}
                        proofs = []

                        def retention(tool, arguments):
                            if tool == "memory_inspect" and arguments == probe:
                                if not proofs:
                                    proofs.append(None)
                                    raise c.AuthorityClientError("retention unavailable")
                                proof = rpc(tool, arguments)
                                proofs.append(proof)
                                return proof
                            return rpc(tool, arguments)

                        with patch.object(client, "call", side_effect=retention):
                            self.assertEqual(
                                self.call("token.search", **request),
                                {"status": "unavailable"},
                            )
                            self.assertEqual(proofs, [None])
                            self.check_index(self.ids[1:])
                            # The next call must obtain a real, scoped negative
                            # before it can discard both derived token rows.
                            self.assertEqual(
                                self.call("token.search", **request), {"results": []}
                            )
                        self.assertGreater(len(proofs), 1)
                        for proof in proofs[1:]:
                            self.assertEqual(proof, {"id": self.ids[1], "retained": False})
                            self.assertIs(proof["retained"], False)
                        self.check_index([])
                    self.call("forget")
        self.assertEqual(
            calls,
            {"memory_health", "memory_inspect", "memory_select_retained_revision"},
        )

    def test_cli(self):
        import subprocess
        import sys

        def invoke(op, data, *flags):
            return subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "palimpsest.cognition",
                    op,
                    "--native",
                    str(self.root / "store.db"),
                    "--namespace",
                    "demo",
                    "--workspace",
                    "desk",
                    "--sidecar",
                    str(self.root / "cli"),
                    *flags,
                ],
                text=True,
                input=json.dumps(data),
                capture_output=True,
                check=False,
                env=dict(os.environ, PALIMPSEST_COGNITION_TOKEN=self.actor["token"]),
            )

        self.assertNotEqual(invoke("bind", {"ids": self.ids}).returncode, 0)
        result = invoke("bind", {"ids": self.ids}, "--confirm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            len(json.loads(invoke("retrieve", {"query": "paper"}).stdout)["items"]), 2
        )
        self.assertNotEqual(
            invoke("retrieve", {"query": "paper", "records": []}).returncode, 0
        )
        self.assertEqual(invoke("forget", {}, "--confirm").returncode, 0)

    def test_wrong_backend_receives_no_source_ids(self):
        from unittest.mock import patch

        self.bind()
        other = c.Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        with (
            patch.object(other._client, "health"),
            patch.object(
                other._client, "inspect", side_effect=AssertionError("ID forwarded")
            ),
        ):
            with self.assertRaises(PermissionError):
                c.run(self.db, other, "refs", {})

    def test_unsafe_directory(self):
        bad = self.root / "bad"
        bad.mkdir()
        bad.chmod(0o755)
        with self.assertRaises(PermissionError):
            c.sidecar(bad)
        bad.chmod(0o700)
        (bad / "cognition.db").symlink_to(self.folder / "cognition.db")
        with self.assertRaises(OSError):
            c.sidecar(bad)
