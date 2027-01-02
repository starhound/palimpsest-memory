import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from palimpsest import cognition as c
from palimpsest.security import AuthenticationError, CredentialRegistry
from palimpsest.store import Store


class SelectorIntegration(unittest.TestCase):
    def setUp(self):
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
            self.remember(f"Paper label release version {i}.")
            for i in (1, 2)
        ]
        self.registry = CredentialRegistry(self.store)
        self.actor = self.registry.provision("one", "test", "desk")
        self.source = c.Native(self.store, self.actor["token"])

    def remember(self, content, *, visibility="global", owner_agent=None,
                 owner_deployment=None, category="general", t_valid=None):
        row = self.store.remember(
            content,
            "user",
            category=category,
            t_valid=t_valid,
            visibility=visibility,
            owner_agent=owner_agent,
            owner_deployment=owner_deployment,
        )
        self.store.provenance_repair(row["id"], source_ref="tests/test_cognition_selector.py")
        return row["id"]

    def select(self, query="paper", budget=None, **kwargs):
        return self.source.select(
            query, budget or {"max_ids": 32, "max_bytes": 4096}, **kwargs
        )

    def open_sidecar(self, name="sidecar"):
        db = c.sidecar(self.root / name)
        self.addCleanup(db.close)
        db.execute("BEGIN IMMEDIATE")
        return db

    def call(self, db, op, **args):
        return c.run(db, self.source, op, args, confirm=True, session="one")

    def test_read_only_selection_does_not_create_sidecar_state(self):
        db = self.open_sidecar()
        before = (self.root / "sidecar" / "cognition.db").read_bytes()
        result = self.select()
        self.assertEqual(result["version"], "cognition-selection-v2")
        self.assertEqual(result["query"], "paper")
        self.assertFalse(result["filters"]["semantic"])
        self.assertEqual(
            [item["id"] for item in result["refs"]], sorted(self.ids)
        )
        self.assertEqual([item["reason"]["rank"] for item in result["refs"]], [1, 2])
        self.assertNotIn("count", json.dumps(result))
        self.assertNotIn("timing", json.dumps(result))
        self.assertEqual(db.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'cog_*'"
        ).fetchall(), [])
        self.assertEqual(
            (self.root / "sidecar" / "cognition.db").read_bytes(), before
        )
        fresh = self.root / "not-opened"
        self.assertFalse(fresh.exists())
        self.select()
        self.assertFalse(fresh.exists())

    def test_zero_candidates_and_hidden_record_invariance(self):
        visible = self.select("paper")
        hidden = self.remember(
            "Paper label release hidden.",
            visibility="private",
            owner_agent="two",
            owner_deployment="test",
        )
        unchanged = self.select("paper")
        self.assertEqual(unchanged, visible)
        self.assertNotIn(hidden, json.dumps(unchanged))
        foreign = self.remember("Other foreignzone record.", visibility="global")
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET workspace='foreign' WHERE id=?", (foreign,)
            )
        self.assertEqual(self.select("foreignzone")["refs"], [])
        self.assertEqual(self.select("zzzz-unmatched")["refs"], [])
        self.assertEqual(self.select("the and of")["refs"], [])
        empty = self.select("the and of")
        self.assertEqual(empty["digest"], self.select("the and of")["digest"])

    def test_ineligible_categories_temporal_stale_conflict_are_excluded(self):
        eligible = self.remember("Cedar eligible record.")
        future = self.remember(
            "Cedar future record.", t_valid="2099-01-01T00:00:00Z"
        )
        expired = self.remember("Cedar expired record.")
        stale = self.remember("Cedar stale record.")
        conflict = self.remember("Cedar conflict record.")
        secret = self.remember("Cedar secret record.", category="secret")
        private = self.remember(
            "Cedar private record.",
            visibility="private",
            owner_agent="two",
            owner_deployment="test",
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET t_invalid='2000-01-01T00:00:00Z' WHERE id=?",
                (expired,),
            )
            db.execute(
                "UPDATE memories SET stale_status='unverifiable' WHERE id=?",
                (stale,),
            )
            db.execute(
                "UPDATE memories SET conflict_status='unresolved' WHERE id=?",
                (conflict,),
            )
        result = self.select("Cedar cedar", {"max_ids": 32, "max_bytes": 8192})
        selected = [item["id"] for item in result["refs"]]
        self.assertIn(eligible, selected)
        for hidden in (future, expired, stale, conflict, secret, private):
            self.assertNotIn(hidden, selected)
            self.assertNotIn(hidden, json.dumps(result))
        # A revoked member is dropped from a fresh explicit selection.
        self.store.forget(eligible)
        after = self.select("Cedar", {"max_ids": 32, "max_bytes": 8192})
        self.assertNotIn(eligible, [item["id"] for item in after["refs"]])
        # A revoked caller credential is denied before any candidate is read.
        admin = self.registry.provision("root", "test", "desk", "admin")
        self.registry.revoke(
            self.actor["credential_id"],
            actor=self.registry.authenticate(admin["token"]),
        )
        with self.assertRaises(AuthenticationError):
            self.select("Cedar")

    def after_ranking(self, action):
        # WAL lets another writer commit while selection holds its read snapshot.
        db = sqlite3.connect(self.store._path, isolation_level=None)
        try:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            db.close()
        rank = c._select_candidates
        calls = []

        def intercept(*args, **kwargs):
            selection = rank(*args, **kwargs)
            calls.append(selection)
            action(selection, len(calls))
            return selection

        return patch.object(c, "_select_candidates", side_effect=intercept)

    def test_delivery_refills_a_forgotten_top_hit_from_a_fresh_snapshot(self):
        budget = {"max_ids": 1, "max_bytes": 1024}
        first, other = sorted(self.ids)
        before = self.select(budget=budget)
        self.assertEqual([r["id"] for r in before["refs"]], [first])
        self.assertEqual(before["truncation"], "confirmed")

        def withdraw(selection, attempt):
            if attempt == 1:
                self.assertEqual(selection, before)
                self.store.forget(first)

        with self.after_ranking(withdraw) as rank:
            delivered = self.select(budget=budget)
        control = self.select(budget=budget)
        self.assertEqual([r["id"] for r in control["refs"]], [other])
        self.assertEqual(control["truncation"], "none")
        self.assertNotIn(first, json.dumps(delivered))
        self.assertEqual(delivered, control)
        self.assertEqual(rank.call_count, 2)

    def test_delivery_recomputes_truncation_when_an_omitted_row_is_withdrawn(self):
        first, omitted = sorted(self.ids)
        budget = {"max_ids": 1, "max_bytes": 1024}

        def withdraw(selection, attempt):
            if attempt == 1:
                self.assertEqual(selection["truncation"], "confirmed")
                self.store.forget(omitted)

        with self.after_ranking(withdraw):
            delivered = self.select(budget=budget)
        self.assertEqual([r["id"] for r in delivered["refs"]], [first])
        self.assertEqual(delivered["truncation"], "none")
        self.assertEqual(delivered, self.select(budget=budget))

    def test_delivery_rechecks_a_changed_revision_even_when_ids_still_match(self):
        before = self.select()

        def change_time(selection, attempt):
            if attempt == 1:
                self.assertEqual(selection, before)
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE memories SET t_valid=? WHERE id=?",
                        ("2024-02-15T12:00:00Z", self.ids[0]),
                    )

        with self.after_ranking(change_time):
            delivered = self.select()
        current = self.select()
        self.assertEqual([r["id"] for r in current["refs"]], sorted(self.ids))
        self.assertNotEqual(current["digest"], before["digest"])
        self.assertEqual(delivered, current)

    def test_delivery_reauthenticates_the_explicit_principal_without_fallback(self):
        other = self.registry.provision("two", "test", "desk")
        admin = self.registry.provision("root", "test", "desk", "admin")
        actor = self.registry.authenticate(admin["token"])
        private = self.remember("Paper private note.", visibility="private",
                                owner_agent="two", owner_deployment="test")
        before = self.select(principal=other["token"])
        self.assertIn(private, [r["id"] for r in before["refs"]])

        def revoke(selection, attempt):
            self.assertEqual(selection, before)
            self.registry.revoke(other["credential_id"], actor=actor)

        with self.after_ranking(revoke) as rank, self.assertRaises(AuthenticationError):
            self.select(principal=other["token"])
        self.assertEqual(rank.call_count, 1)
        self.assertEqual([r["id"] for r in self.select()["refs"]], sorted(self.ids))

    def test_delivery_repeated_changes_fail_closed_after_one_refill(self):
        def withdraw(selection, attempt):
            self.store.forget(selection["refs"][0]["id"])

        with self.after_ranking(withdraw) as rank, self.assertRaises(c._Unavailable):
            self.select(budget={"max_ids": 1, "max_bytes": 1024})
        self.assertEqual(rank.call_count, 2)
        self.assertEqual(self.select()["refs"], [])

    def test_delivery_hook_refuses_changed_evidence_without_retry(self):
        withdrawn = []

        def withdraw(selection, attempt):
            ident = selection["refs"][0]["id"]
            self.store.forget(ident)
            withdrawn.append(ident)

        with self.after_ranking(withdraw) as rank:
            result = self.select(hook=True)
        self.assertEqual(withdrawn, [min(self.ids)])
        self.assertEqual(rank.call_count, 1)
        self.assertEqual(result, {"status": "unavailable"})

    def test_delivery_hook_enforces_deadline_after_ranking(self):
        clock = [0.0]

        def expire(selection, attempt):
            clock[0] = c.HOOK_DEADLINE_MS / 1000

        with self.after_ranking(expire) as rank, patch.object(
            c, "monotonic", side_effect=lambda: clock[0]
        ):
            result = self.select(hook=True)
        self.assertEqual(clock, [0.5])
        self.assertEqual(rank.call_count, 1)
        self.assertEqual(result, {"status": "unavailable"})

    def test_deterministic_order_and_stable_tie_break(self):
        first = self.select("paper")
        second = self.select("paper")
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual(
            [item["id"] for item in first["refs"]],
            [item["id"] for item in second["refs"]],
        )
        self.assertEqual(
            [item["id"] for item in first["refs"]],
            sorted([item["id"] for item in first["refs"]]),
        )
        self.assertEqual(
            first["refs"][0]["reason"]["lexical_match_score"],
            first["refs"][1]["reason"]["lexical_match_score"],
        )
        self.assertEqual(
            first["refs"][0]["reason"]["support_score"],
            first["refs"][1]["reason"]["support_score"],
        )

    def test_v1_selection_requires_explicit_reselection(self):
        current = self.select("paper")
        legacy_core = {key: current[key] for key in
                       ("query", "budget", "scope", "filters", "refs")}
        legacy = {"version": "cognition-selection-v1", **legacy_core}
        legacy["digest"] = c._digest({"version": legacy["version"], **legacy_core})
        db = self.open_sidecar("legacy-v1")
        with self.assertRaisesRegex(ValueError, "explicitly reselect"):
            c.run(db, self.source, "bind",
                  {"ids": [item["id"] for item in current["refs"]], "selection": legacy},
                  confirm=True)
        self.assertEqual(db.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'cog_*'"
        ).fetchall(), [])

    def test_explicit_confirmation_and_bind_compatibility(self):
        selection = self.select()
        db = self.open_sidecar()
        with self.assertRaises(PermissionError):
            c.run(
                db,
                self.source,
                "bind",
                {"ids": self.ids, "selection": selection},
            )
        self.assertEqual(db.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'cog_*'"
        ).fetchall(), [])
        bound = self.call(db, "bind", ids=self.ids, selection=selection)
        self.assertEqual(
            [ref["id"] for ref in bound["refs"]], self.ids
        )
        self.assertEqual(
            {ref["id"]: ref["revision"] for ref in bound["refs"]},
            {item["id"]: item["revision"] for item in selection["refs"]},
        )
        # Legacy ids-only bind remains unchanged in a fresh sidecar.
        old_db = self.open_sidecar("legacy")
        legacy = self.call(old_db, "bind", ids=self.ids[:1])
        self.assertEqual([ref["id"] for ref in legacy["refs"]], self.ids[:1])

    def test_selection_bound_bind_rejects_stale_revision_without_artifact(self):
        selection = self.select("paper")
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Paper label release changed.", self.ids[0]),
            )
            db.execute(
                "UPDATE memory_fts SET content=? WHERE rowid=(SELECT rowid FROM memories WHERE id=?)",
                ("Paper label release changed.", self.ids[0]),
            )
        db = self.open_sidecar("stale")
        before = (self.root / "stale" / "cognition.db").read_bytes()
        before_files = sorted(p.name for p in (self.root / "stale").iterdir())
        self.assertEqual(
            c.run(
                db,
                self.source,
                "bind",
                {"ids": [self.ids[0]], "selection": selection},
                confirm=True,
            ),
            {"status": "unavailable"},
        )
        self.assertEqual(db.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'cog_*'"
        ).fetchall(), [])
        self.assertEqual((self.root / "stale" / "cognition.db").read_bytes(), before)
        self.assertEqual(
            sorted(p.name for p in (self.root / "stale").iterdir()), before_files
        )
        # A fresh target is validated before sidecar creation.
        fresh = self.root / "fresh-after-stale"
        with self.assertRaises(c._Unavailable):
            c.validate_bind_selection(self.source, [self.ids[0]], selection)
        self.assertFalse(fresh.exists())
        # The explicit refresh is a distinct selection and permits a new bind.
        refreshed = self.select("paper")
        self.assertNotEqual(refreshed["digest"], selection["digest"])
        refreshed_item = next(
            item for item in refreshed["refs"] if item["id"] == self.ids[0]
        )
        old_item = next(
            item for item in selection["refs"] if item["id"] == self.ids[0]
        )
        self.assertNotEqual(
            refreshed_item["revision"], old_item["revision"]
        )
        valid_db = self.open_sidecar("fresh-after-refresh")
        bound = self.call(
            valid_db, "bind", ids=[self.ids[0]], selection=refreshed
        )
        self.assertEqual(bound["refs"][0]["id"], self.ids[0])

    def test_end_to_end_revoke_invalidates_without_substitution(self):
        selection = self.select("paper")
        db = self.open_sidecar()
        bound = self.call(db, "bind", ids=self.ids, selection=selection)
        a, b = bound["refs"]
        self.call(
            db,
            "timeline.put",
            key="release",
            ref=a,
            valid_from="2025-01-01T00:00:00Z",
        )
        self.call(
            db,
            "episodes.event_append",
            events=[
                dict(
                    episode_key="one",
                    project_key="p1",
                    occurred_at="2025-01-01T00:00:00Z",
                    ref=a,
                ),
                dict(
                    episode_key="two",
                    project_key="p2",
                    occurred_at="2025-02-01T00:00:00Z",
                    ref=b,
                ),
            ],
        )
        self.call(db, "episodes.rebuild")
        self.assertEqual(
            [item["id"] for item in self.call(db, "retrieve", query="paper")["refs"]],
            self.ids,
        )
        self.store.forget(self.ids[0])
        self.assertEqual(
            self.call(db, "retrieve", query="paper"),
            {"status": "unavailable"},
        )
        # Pinned refs remain the original exact set; nothing was substituted.
        stored = json.loads(
            db.execute("SELECT refs FROM cog_binding").fetchone()[0]
        )
        self.assertEqual(stored, bound["refs"])
        # Subset recall rebuilds from the remaining readable member, not a reselect.
        units = self.call(db, "episodes.recall")["units"]
        self.assertTrue(units)
        blob = json.dumps(units)
        self.assertNotIn(self.ids[0], blob)
        self.assertIn(self.ids[1], blob)
        # Re-selection is a separate explicit read and returns only live members.
        fresh = self.select("paper")
        self.assertEqual([item["id"] for item in fresh["refs"]], self.ids[1:])
        self.assertNotEqual(fresh["digest"], selection["digest"])

    def test_collection_boundaries_report_truncation_without_binding(self):
        # Selection accepts larger source collections while each returned working
        # set remains capped at 32 exact references.
        for count in (1, 32, 33, 40):
            marker = f"Boundary{count} paper"
            ids = [self.remember(f"{marker} record {i}.") for i in range(count)]
            selection = self.source.select(
                marker, {"max_ids": 32, "max_bytes": 100000}
            )
            self.assertEqual(len(selection["refs"]), min(count, 32))
            self.assertEqual(selection["truncation"], "confirmed" if count > 32 else "none")
            self.assertEqual(selection["digest"], c._digest(c._selection_core(selection)))
            self.assertEqual(len(ids), count)

    def test_truncation_reports_budget_overflow_and_unknown_ceiling(self):
        rows = [
            {"id": f"id-{i}", "revision": f"rev-{i}",
             "content": f"paper item {i}", "lexical_match_score": 1.0 - i / 100,
             "support_score": 1.0}
            for i in range(3)
        ]
        scope = {"backend": "native", "namespace": "demo", "workspace": "desk", "digest": "x"}
        full = c._select_candidates("paper", {"max_ids": 3, "max_bytes": 1000},
                                    scope, {}, rows[:3])
        self.assertEqual(full["truncation"], "none")
        self.assertEqual(full["digest"], c._digest(c._selection_core(full)))
        small = c._select_candidates("paper", {"max_ids": 1, "max_bytes": 1000},
                                     scope, {}, rows[:2])
        self.assertEqual(small["truncation"], "confirmed")
        saturated = c._select_candidates("paper", {"max_ids": 3, "max_bytes": 1000},
                                         scope, {}, rows[:2], candidate_saturated=True)
        self.assertEqual(saturated["truncation"], "unknown")

    def test_hidden_candidates_do_not_change_selection_or_truncation_status(self):
        visible_id = self.ids[0]
        scope, visible_records = self.source.snapshot([visible_id])
        visible = {"id": visible_id, "score": 1.0,
                   "lexical_match_score": 0.8, "support_score": 1.0}
        hidden_rows = [
            {"id": f"hidden-{i}", "score": 2.0,
             "lexical_match_score": 1.0, "support_score": 1.0}
            for i in range(63)
        ]
        def run(raw_rows):
            with (
                patch.object(type(self.store), "search", return_value=raw_rows),
                patch.object(self.source, "_snapshot_rows",
                             return_value=(scope, visible_records)),
            ):
                return self.source.select("paper", {"max_ids": 1, "max_bytes": 1000})

        baseline = run([visible])
        with_hidden = run([*hidden_rows, visible])
        self.assertEqual(with_hidden, baseline)
        self.assertEqual(with_hidden["truncation"], "none")

    def test_candidate_fetch_ceiling_is_backend_specific(self):
        real_search = type(self.store).search
        native_limits = []

        def native_search(query, *, limit, **kwargs):
            native_limits.append(limit)
            return real_search(self.store, query, limit=limit, **kwargs)

        with patch.object(type(self.store), "search", side_effect=native_search):
            self.source.select("paper", {"max_ids": 1, "max_bytes": 10000})
        self.assertEqual(native_limits, [64])

        # OpenSearch intentionally relies on its documented fixed 20-hit API
        # ceiling rather than issuing an unbounded authority search.
        from palimpsest.cognition import Authority
        authority = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        hits = [{"id": f"remote-{i}", "revision": 1} for i in range(20)]
        records = [
            {"id": hit["id"], "revision": f"revision-{i}",
             "content": f"paper result {i}"}
            for i, hit in enumerate(hits)
        ]
        with (
            patch.object(authority, "_preflight"),
            patch.object(authority._client, "search_hybrid", return_value={"results": hits}) as search,
            patch.object(authority, "snapshot", return_value=(authority._scope, records)),
        ):
            selection = authority.select("paper", {"max_ids": 32, "max_bytes": 10000})
        self.assertEqual(search.call_args.kwargs["limit"], 20)
        self.assertEqual(selection["truncation"], "unknown")

    def test_opensearch_malformed_page_cannot_report_empty_or_bypass_limit(self):
        from palimpsest.cognition import Authority, _Unavailable

        authority = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        for page in ([{}], [{"id": "", "revision": 1}], [{"id": "a", "revision": 1}] * 2,
                     [{"id": str(i), "revision": 1} for i in range(3)], [{"id": "a"}],
                     [{"id": "a", "revision": True}], [{"id": "a", "revision": 0}]):
            with (self.subTest(page=page), patch.object(authority, "_preflight"),
                  patch.object(authority._client, "search_hybrid", return_value={"results": page}),
                  patch.object(authority, "snapshot", return_value=(authority._scope, [])) as read):
                with self.assertRaises(_Unavailable):
                    authority.select("paper", {"max_ids": 2, "max_bytes": 1000})
                read.assert_not_called()

    def test_opensearch_reranks_corrections_even_on_short_pages(self):
        from palimpsest.cognition import Authority, _Unavailable

        authority = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        page = {"results": [{"id": "a", "revision": 1}]}
        budget = {"max_ids": 2, "max_bytes": 1000}
        for hook, sticky in ((False, False), (False, True), (True, True)):
            replies = [page, page if sticky else {"results": []}]
            with (self.subTest(hook=hook, sticky=sticky), patch.object(authority, "_preflight"),
                  patch.object(authority._client, "search_hybrid", side_effect=replies) as search,
                  patch.object(authority._client, "inspect", return_value={
                      "id": "a", "namespace": "demo", "workspace": "desk", "revision": 2,
                      "status": "active", "conflict_status": None, "category": "general",
                      "source": "fixture", "content": "unrelated orchard",
                  }), patch.object(authority._client, "select_retained_revision") as retained):
                if hook:
                    self.assertEqual(authority.select("paper", budget, hook=True), {"status": "unavailable"})
                elif sticky:
                    with self.assertRaises(_Unavailable):
                        authority.select("paper", budget)
                else:
                    self.assertEqual(authority.select("paper", budget)["refs"], [])
                self.assertEqual(search.call_count, 1 if hook else 2)
                retained.assert_not_called()

    def test_opensearch_refills_saturated_page_after_stale_readback(self):
        from palimpsest.cognition import Authority

        authority = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        visible_id = "authorized-fresh-result"
        visible = {"id": visible_id, "revision": "revision-visible",
                   "content": "paper alpha beta"}
        hidden = [{"id": f"withdrawn-{i}", "revision": 1} for i in range(20)]
        page = [{"id": visible_id, "revision": 1}]
        search_responses = [
            {"results": hidden},
            {"results": page},
        ]
        calls = []

        def search(query, *, limit, prefetch):
            calls.append((query, limit, prefetch))
            return search_responses.pop(0)

        def snapshot(ids, *, partial=False, _ranked=None):
            self.assertTrue(partial)
            return authority._scope, [visible] if ids == [visible_id] else []

        with (patch.object(authority, "_preflight"),
              patch.object(authority._client, "search_hybrid", side_effect=search),
              patch.object(authority, "snapshot", side_effect=snapshot)):
            selected = authority.select("paper alpha beta", {"max_ids": 32, "max_bytes": 10000})

        self.assertEqual(calls, [("paper alpha beta", 20, False)] * 2)
        control = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        with (patch.object(control, "_preflight"),
              patch.object(control._client, "search_hybrid", return_value={"results": page}),
              patch.object(control, "snapshot", return_value=(control._scope, [visible]))):
            absent_control = control.select("paper alpha beta", {"max_ids": 32, "max_bytes": 10000})
        self.assertEqual(selected, absent_control)
        self.assertEqual([item["id"] for item in selected["refs"]], [visible_id])
        self.assertEqual(selected["refs"][0]["reason"]["lexical_match_score"], 1.0)
        self.assertEqual(selected["truncation"], "none")

    def test_opensearch_sticky_saturated_stale_page_is_unavailable(self):
        from palimpsest.cognition import Authority, _Unavailable

        authority = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        hits = [{"id": f"withdrawn-{i}", "revision": 1} for i in range(20)]
        calls = []
        with (patch.object(authority, "_preflight"),
              patch.object(authority._client, "search_hybrid", side_effect=lambda *a, **k: calls.append(1) or {"results": hits}),
              patch.object(authority, "snapshot", return_value=(authority._scope, []))):
            with self.assertRaises(_Unavailable):
                authority.select("paper", {"max_ids": 32, "max_bytes": 10000})
        self.assertEqual(len(calls), 2)

    def test_opensearch_hook_does_not_retry_saturated_stale_page(self):
        from palimpsest.cognition import Authority

        authority = Authority("http://127.0.0.1:15301/mcp", "demo", "desk", "r" * 32)
        hits = [{"id": f"withdrawn-{i}", "revision": 1} for i in range(20)]
        calls = []
        with (patch.object(authority, "_preflight"),
              patch.object(authority._client, "search_hybrid", side_effect=lambda *a, **k: calls.append(1) or {"results": hits}),
              patch.object(authority, "snapshot", return_value=(authority._scope, []))):
            result = authority.select("paper", {"max_ids": 32, "max_bytes": 10000}, hook=True)
        self.assertEqual(result, {"status": "unavailable"})
        self.assertEqual(len(calls), 1)

    def test_budget_caps_ids_bytes_and_chars(self):
        for index in range(4):
            self.remember(f"Paper extra record number {index} " + "x" * (index * 8) + ".")
        result = self.select("paper", {"max_ids": 3, "max_bytes": 100000})
        self.assertLessEqual(len(result["refs"]), 3)
        self.assertEqual(len(result["refs"]), 3)
        total = sum(item["reason"]["content_bytes"] for item in result["refs"])
        self.assertLessEqual(total, 100000)
        tight = self.select("paper", {"max_ids": 32, "max_bytes": 45})
        self.assertLessEqual(
            sum(item["reason"]["content_bytes"] for item in tight["refs"]), 45
        )
        self.assertTrue(tight["refs"])
        chars = self.select("paper", {"max_ids": 32, "max_chars": 45})
        self.assertLessEqual(
            sum(item["reason"]["content_chars"] for item in chars["refs"]), 45
        )
        with self.assertRaises(ValueError):
            self.select("paper", {"max_ids": 33, "max_bytes": 100})
        with self.assertRaises(ValueError):
            self.select("paper", {"max_ids": 2})
        with self.assertRaises(ValueError):
            self.select("paper", {"max_ids": 2, "max_bytes": 0})
        with self.assertRaises(ValueError):
            self.select("paper", {"max_bytes": 100, "unexpected": True})
        # Oversized top-ranked memory is skipped rather than truncated.
        self.remember("Paper " + "y" * 500 + ".")
        skip = self.select("paper", {"max_ids": 1, "max_bytes": 60})
        self.assertEqual(len(skip["refs"]), 1)
        self.assertLessEqual(skip["refs"][0]["reason"]["content_bytes"], 60)

    def test_hook_envelope_deadline_and_no_retry(self):
        result = self.select(
            "paper", {"max_ids": 32, "max_bytes": 100000}, hook=True
        )
        encoded = json.dumps(
            result, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), c.HOOK_ENVELOPE_BYTES)
        self.assertEqual(c.HOOK_DEADLINE_MS, 500)
        self.assertLessEqual(
            sum(item["reason"]["content_bytes"] for item in result["refs"]),
            c.HOOK_ENVELOPE_BYTES,
        )
        self.assertEqual(result["budget"]["max_bytes"], c.HOOK_ENVELOPE_BYTES)
        self.assertEqual(
            result["digest"], c._digest(c._selection_core(result))
        )
        real_search = type(self.source._store).search
        calls = []
        def interrupted(store, *args, **kwargs):
            calls.append(1)
            raise sqlite3.OperationalError("interrupted")
        with patch.object(type(self.source._store), "search", interrupted):
            self.assertEqual(
                self.source.select("paper", {"max_bytes": 100}, hook=True),
                {"status": "unavailable"},
            )
        self.assertEqual(len(calls), 1)
        self.assertIs(type(self.source._store).search, real_search)

    def test_revalidate_selection_status_and_mixed_set(self):
        selection = self.select("paper")
        self.assertEqual(
            c.revalidate_selection(self.source, selection), {"status": "ok"}
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Paper label release changed.", self.ids[1]),
            )
            db.execute(
                "UPDATE memory_fts SET content=? WHERE rowid=(SELECT rowid FROM memories WHERE id=?)",
                ("Paper label release changed.", self.ids[1]),
            )
        changed = c.revalidate_selection(self.source, selection)
        self.assertEqual(changed, {"status": "selection_changed"})
        self.assertNotIn(self.ids[0], json.dumps(changed))
        self.assertNotIn(selection["digest"], json.dumps(changed))
        # Mixed changed + revoked is unavailable for the entire set, with no
        # refs, count, digest or per-record classification in the response.
        self.store.forget(self.ids[0])
        mixed = c.revalidate_selection(self.source, selection)
        self.assertEqual(mixed, {"status": "selection_unavailable"})
        blob = json.dumps(mixed)
        for value in (self.ids[0], self.ids[1], selection["digest"], "count", "changed"):
            self.assertNotIn(value, blob)
        self.assertEqual(
            c.revalidate_selection(self.source, {"version": "bad"}),
            {"status": "selection_unavailable"},
        )

    def test_protected_scope_filter_never_reports_hidden_counts(self):
        visible = self.remember("Cedar visible record.")
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET visibility='private',owner_agent='one',owner_deployment='test' WHERE id=?",
                (visible,),
            )
        hidden = self.remember(
            "Cedar protected record.",
            visibility="private",
            owner_agent="two",
            owner_deployment="test",
        )
        result = self.select("Cedar", {"max_ids": 32, "max_bytes": 4096})
        blob = json.dumps(result, sort_keys=True)
        self.assertIn(visible, blob)
        self.assertNotIn(hidden, blob)
        for key in ("count", "total", "hidden", "timing", "elapsed"):
            self.assertNotIn(key, blob)
        # The same query for another principal sees only its own records.
        other = self.registry.provision("two", "test", "desk")
        other_source = c.Native(self.store, other["token"])
        other_result = other_source.select(
            "Cedar", {"max_ids": 32, "max_bytes": 4096}
        )
        self.assertEqual(
            [item["id"] for item in other_result["refs"]], [hidden]
        )
        self.assertNotIn(visible, json.dumps(other_result))

    def test_cli_select_and_prevalidated_stale_bind(self):
        def invoke(op, data, *flags, sidecar=None):
            argv = [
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
                *flags,
            ]
            if sidecar is not None:
                argv += ["--sidecar", str(sidecar)]
            return subprocess.run(
                argv,
                text=True,
                input=json.dumps(data),
                capture_output=True,
                check=False,
                env=dict(os.environ, PALIMPSEST_COGNITION_TOKEN=self.actor["token"]),
            )

        selected = invoke(
            "select", {"query": "paper", "budget": {"max_ids": 2, "max_bytes": 200}}
        )
        self.assertEqual(selected.returncode, 0, selected.stderr)
        selection = json.loads(selected.stdout)
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Paper label release changed.", self.ids[0]),
            )
            db.execute(
                "UPDATE memory_fts SET content=? WHERE rowid=(SELECT rowid FROM memories WHERE id=?)",
                ("Paper label release changed.", self.ids[0]),
            )
        fresh = self.root / "cli-fresh"
        stale = invoke(
            "bind",
            {"ids": [self.ids[0]], "selection": selection},
            "--confirm",
            sidecar=fresh,
        )
        self.assertNotEqual(stale.returncode, 0)
        self.assertFalse(fresh.exists())
        refreshed = invoke(
            "select", {"query": "paper", "budget": {"max_ids": 2, "max_bytes": 200}}
        )
        good = invoke(
            "bind",
            {"ids": [self.ids[0]], "selection": json.loads(refreshed.stdout)},
            "--confirm",
            sidecar=fresh,
        )
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertTrue((fresh / "cognition.db").exists())


if __name__ == "__main__":
    unittest.main()
