"""Unit tests for palimpsest.merge (deterministic MELD-style merge protocol).

All merge behaviour is tested against a lightweight FakeStore so this file
passes independently of palimpsest.store progress. One integration-style
test exercises the real Store and is skipped unless it exposes list_facts
(store v0.2 contract). No LLM calls anywhere.
"""
import unittest

from palimpsest.merge import apply_plan, export_facts, plan_merge

try:
    from palimpsest.store import Store as RealStore
    _HAS_LIST_FACTS = hasattr(RealStore, "list_facts")
except Exception:  # store not importable (mid-upgrade): integration test skips
    RealStore = None
    _HAS_LIST_FACTS = False


def make_fact(fid, content, t_valid, entities, source="merge-test", category="general",
              status="active"):
    return {
        "id": fid,
        "content": content,
        "source": source,
        "category": category,
        "t_valid": t_valid,
        "entities": list(entities),
        "status": status,
        "chain_root": fid,
    }


class FakeStore:
    """Lightweight stand-in for the v0.2 Store contract used by merge:
    list_facts() / remember() / correct(). Records every call."""

    def __init__(self, facts=None):
        self._facts = []
        self._next = 0
        self.remember_calls = []
        self.correct_calls = []
        for f in facts or []:
            fact = dict(f)
            if not fact.get("id"):
                self._next += 1
                fact["id"] = f"fake-{self._next}"
            self._facts.append(fact)

    def list_facts(self):
        return [dict(f) for f in self._facts if f.get("status", "active") == "active"]

    def remember(self, content, source, category="general", request_id=None, t_valid=None,
                 entities=None):
        self._next += 1
        fact = {
            "id": f"fake-{self._next}",
            "content": content,
            "source": source,
            "category": category,
            "t_valid": t_valid,
            "entities": list(entities or []),
            "status": "active",
            "chain_root": None,
        }
        self._facts.append(fact)
        self.remember_calls.append(dict(fact))
        return dict(fact)

    def correct(self, id, content, source, t_valid=None):
        target = next((f for f in self._facts if f.get("id") == id), None)
        if target is None:
            raise ValueError(f"memory not available: {id}")
        target["status"] = "superseded"
        self._next += 1
        fact = {
            "id": f"fake-{self._next}",
            "content": content,
            "source": source,
            "category": target.get("category", "general"),
            "t_valid": t_valid or target.get("t_valid"),
            "entities": list(target.get("entities") or []),
            "status": "active",
            "chain_root": target.get("chain_root"),
        }
        self._facts.append(fact)
        self.correct_calls.append({"id": id, "content": content, "source": source,
                                   "t_valid": t_valid})
        return dict(fact)


class TestPlanMergeStructure(unittest.TestCase):
    def test_plan_has_all_keys(self):
        plan = plan_merge([], [])
        self.assertEqual(sorted(plan.keys()),
                         sorted(["add", "supersede", "reverse_supersede", "conflicts",
                                 "duplicates", "links"]))
        for key in plan:
            self.assertEqual(plan[key], [])

    def test_deterministic(self):
        target = [make_fact("t1", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"])]
        source = [
            make_fact("s1", "Casey runs Debian 13", "2026-09-10T00:00:00Z", ["Casey"]),
            make_fact("s2", "Vultr hosts the relay box", "2026-09-02T00:00:00Z", ["Vultr"]),
        ]
        self.assertEqual(plan_merge(target, source), plan_merge(target, source))


class TestCounterpartMatching(unittest.TestCase):
    def test_newer_source_wins(self):
        target = [make_fact("t1", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"])]
        source = [make_fact("s1", "Casey runs Debian 13", "2026-09-10T00:00:00Z", ["Casey"])]
        plan = plan_merge(target, source)
        self.assertEqual(plan["add"], [])
        self.assertEqual(len(plan["supersede"]), 1)
        entry = plan["supersede"][0]
        self.assertEqual(entry["target_id"], "t1")
        self.assertEqual(entry["new_fact"]["id"], "s1")
        self.assertIn("newer", entry["reason"])
        self.assertEqual(plan["conflicts"], [])
        self.assertEqual(plan["reverse_supersede"], [])
        self.assertIn({"type": "supersedes", "from": "s1", "to": "t1"}, plan["links"])

    def test_newer_target_wins_source_not_added(self):
        target = [make_fact("t1", "Casey runs Debian 13", "2026-09-10T00:00:00Z", ["Casey"])]
        source = [make_fact("s1", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"])]
        plan = plan_merge(target, source)
        self.assertEqual(plan["add"], [])
        self.assertEqual(plan["supersede"], [])
        self.assertEqual(len(plan["reverse_supersede"]), 1)
        entry = plan["reverse_supersede"][0]
        self.assertEqual(entry["target_id"], "t1")
        self.assertEqual(entry["source_id"], "s1")
        self.assertIn({"type": "supersedes", "from": "t1", "to": "s1"}, plan["links"])
        # Nothing is applied for a reverse supersede.
        store = FakeStore(target)
        summary = apply_plan(store, plan)
        self.assertEqual(store.remember_calls, [])
        self.assertEqual(store.correct_calls, [])
        self.assertEqual(summary["reverse_superseded"], 1)
        self.assertEqual(summary["added"], 0)

    def test_equal_t_valid_is_conflict_not_auto_resolved(self):
        target = [make_fact("t1", "Casey runs Debian 13", "2026-09-05T00:00:00Z", ["Casey"])]
        source = [make_fact("s1", "Casey runs Debian 14", "2026-09-05T00:00:00Z", ["Casey"])]
        plan = plan_merge(target, source)
        self.assertEqual(plan["add"], [])
        self.assertEqual(plan["supersede"], [])
        self.assertEqual(plan["reverse_supersede"], [])
        self.assertEqual(len(plan["conflicts"]), 1)
        conflict = plan["conflicts"][0]
        self.assertEqual(conflict["target_id"], "t1")
        self.assertIn("tie", conflict["reason"])
        self.assertIn({"type": "contradicts", "from": "s1", "to": "t1"}, plan["links"])
        # Conflicts are never applied.
        store = FakeStore(target)
        summary = apply_plan(store, plan)
        self.assertEqual(store.remember_calls, [])
        self.assertEqual(store.correct_calls, [])
        self.assertEqual(summary["conflicts"], 1)
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["superseded"], 0)

    def test_exact_duplicate_skipped(self):
        target = [make_fact("t1", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"])]
        source = [make_fact("s1", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"])]
        plan = plan_merge(target, source)
        self.assertEqual(plan["add"], [])
        self.assertEqual(plan["supersede"], [])
        self.assertEqual(plan["conflicts"], [])
        self.assertEqual(plan["duplicates"], [{"source_id": "s1", "target_id": "t1"}])
        self.assertIn({"type": "same_entity", "from": "s1", "to": "t1"}, plan["links"])
        store = FakeStore(target)
        summary = apply_plan(store, plan)
        self.assertEqual(store.remember_calls, [])
        self.assertEqual(store.correct_calls, [])
        self.assertEqual(summary["duplicates"], 1)

    def test_entity_overlap_without_content_overlap_is_not_counterpart(self):
        # Entity Jaccard = 1.0 but content-token Jaccard = 2/11 < 0.4 -> plain add.
        target = [make_fact("t1", "Casey hosts the primary database cluster",
                            "2026-09-01T00:00:00Z", ["Casey", "PostgreSQL"])]
        source = [make_fact("s1", "Casey crashed during the storm last night",
                            "2026-09-10T00:00:00Z", ["Casey", "PostgreSQL"])]
        plan = plan_merge(target, source)
        self.assertEqual(len(plan["add"]), 1)
        self.assertEqual(plan["add"][0]["id"], "s1")
        self.assertEqual(plan["supersede"], [])
        self.assertEqual(plan["reverse_supersede"], [])
        self.assertEqual(plan["conflicts"], [])

    def test_entity_jaccard_below_threshold_blocks_counterpart(self):
        # Identical content but disjoint entities -> entity Jaccard 0.0 -> add.
        target = [make_fact("t1", "The deploy pipeline is green", "2026-09-10T00:00:00Z", ["Casey"])]
        source = [make_fact("s1", "The deploy pipeline is green", "2026-09-01T00:00:00Z", ["Vultr"])]
        plan = plan_merge(target, source)
        self.assertEqual([f["id"] for f in plan["add"]], ["s1"])
        self.assertEqual(plan["supersede"], [])
        self.assertEqual(plan["reverse_supersede"], [])

    def test_bidirectional_contradiction_is_conflict(self):
        # Source beats t-old but loses to t-new over the same claim.
        target = [
            make_fact("t-old", "Echo runs Debian 12", "2026-09-01T00:00:00Z", ["Echo"]),
            make_fact("t-new", "Echo runs Debian 14 build", "2026-09-20T00:00:00Z", ["Echo"]),
        ]
        source = [make_fact("s1", "Echo runs Debian 13 nightly", "2026-09-10T00:00:00Z", ["Echo"])]
        plan = plan_merge(target, source)
        self.assertEqual(plan["add"], [])
        self.assertEqual(plan["supersede"], [])
        self.assertEqual(plan["reverse_supersede"], [])
        self.assertEqual(len(plan["conflicts"]), 1)
        self.assertIn("bidirectional", plan["conflicts"][0]["reason"])
        store = FakeStore(target)
        apply_plan(store, plan)
        self.assertEqual(store.remember_calls, [])
        self.assertEqual(store.correct_calls, [])


class TestTypedLinks(unittest.TestCase):
    def test_all_link_types_recorded(self):
        target = [
            make_fact("t-dup", "Delta syncs every midnight", "2026-09-01T00:00:00Z", ["Delta"]),
            make_fact("t-old", "Alpha runs Debian 12", "2026-09-01T00:00:00Z", ["Alpha"]),
            make_fact("t-new", "Bravo stores the audit logs", "2026-09-20T00:00:00Z", ["Bravo"]),
            make_fact("t-tie", "Charlie guards the API gateway", "2026-09-05T00:00:00Z", ["Charlie"]),
        ]
        source = [
            make_fact("s-dup", "Delta syncs every midnight", "2026-09-01T00:00:00Z", ["Delta"]),
            make_fact("s-new", "Alpha runs Debian 13", "2026-09-10T00:00:00Z", ["Alpha"]),
            make_fact("s-old-src", "Bravo archives the audit logs", "2026-09-02T00:00:00Z", ["Bravo"]),
            make_fact("s-tie", "Charlie guards the API edge", "2026-09-05T00:00:00Z", ["Charlie"]),
        ]
        plan = plan_merge(target, source)
        self.assertEqual(len(plan["duplicates"]), 1)
        self.assertEqual(len(plan["supersede"]), 1)
        self.assertEqual(len(plan["reverse_supersede"]), 1)
        self.assertEqual(len(plan["conflicts"]), 1)
        self.assertEqual(plan["add"], [])
        links = {(l["type"], l["from"], l["to"]) for l in plan["links"]}
        self.assertEqual(links, {
            ("same_entity", "s-dup", "t-dup"),
            ("supersedes", "s-new", "t-old"),
            ("supersedes", "t-new", "s-old-src"),
            ("contradicts", "s-tie", "t-tie"),
        })


class TestExportAndApply(unittest.TestCase):
    def test_export_facts_uses_list_facts(self):
        store = FakeStore([
            make_fact("t1", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"]),
            make_fact("t2", "Vultr hosts the relay box", "2026-09-02T00:00:00Z", ["Vultr"]),
        ])
        exported = export_facts(store)
        self.assertEqual(exported, store.list_facts())
        self.assertEqual([f["id"] for f in exported], ["t1", "t2"])

    def test_apply_plan_calls_right_methods(self):
        t_old = make_fact("t-old", "Casey runs Debian 12", "2026-09-01T00:00:00Z", ["Casey"],
                          source="target-src")
        s_new = make_fact("s-new", "Casey runs Debian 13", "2026-09-10T00:00:00Z", ["Casey"],
                          source="source-a", category="infra")
        s_extra = make_fact("s-extra", "Vultr hosts the relay box", "2026-09-02T00:00:00Z",
                            ["Vultr"], source="source-b", category="ops")
        plan = plan_merge([t_old], [s_new, s_extra])
        self.assertEqual([f["id"] for f in plan["add"]], ["s-extra"])
        self.assertEqual(len(plan["supersede"]), 1)

        store = FakeStore([t_old])
        summary = apply_plan(store, plan)

        # The add went through remember() with the source fact's full payload.
        self.assertEqual(len(store.remember_calls), 1)
        remembered = store.remember_calls[0]
        self.assertEqual(remembered["content"], "Vultr hosts the relay box")
        self.assertEqual(remembered["source"], "source-b")
        self.assertEqual(remembered["category"], "ops")
        self.assertEqual(remembered["t_valid"], "2026-09-02T00:00:00Z")
        self.assertEqual(remembered["entities"], ["Vultr"])

        # The supersede went through correct(target_id, content, source).
        self.assertEqual(len(store.correct_calls), 1)
        corrected = store.correct_calls[0]
        self.assertEqual(corrected["id"], "t-old")
        self.assertEqual(corrected["content"], "Casey runs Debian 13")
        self.assertEqual(corrected["source"], "source-a")
        self.assertEqual(corrected["t_valid"], "2026-09-10T00:00:00Z")

        self.assertEqual(summary, {
            "added": 1, "superseded": 1, "reverse_superseded": 0, "conflicts": 0,
            "duplicates": 0, "links": 1, "errors": [],
        })

        # End state: old fact superseded (not active), new facts active.
        active_contents = sorted(f["content"] for f in store.list_facts())
        self.assertEqual(active_contents, ["Casey runs Debian 13", "Vultr hosts the relay box"])

    def test_apply_plan_noop_on_empty_plan(self):
        store = FakeStore()
        summary = apply_plan(store, plan_merge([], []))
        self.assertEqual(store.remember_calls, [])
        self.assertEqual(store.correct_calls, [])
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["superseded"], 0)


@unittest.skipUnless(_HAS_LIST_FACTS,
                     "palimpsest.store.Store.list_facts (v0.2) not available")
class TestMergeIntegrationRealStore(unittest.TestCase):
    def test_merge_into_real_store(self):
        import os
        import tempfile
        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as tmp:
            store = RealStore(os.path.join(tmp, "mem.db"),
                              namespace="merge-itest", workspace="ws")
            # Supersession via correct() requires a verified target row.
            remember_verified(store, "Casey runs Debian 12", "integration",
                              t_valid="2026-09-01T00:00:00Z", entities=["Casey"])

            source_facts = [
                make_fact("src-1", "Casey runs Debian 13", "2026-09-10T00:00:00Z", ["Casey"],
                          source="integration-source"),
                make_fact("src-2", "Vultr hosts the relay box", "2026-09-02T00:00:00Z", ["Vultr"],
                          source="integration-source"),
            ]

            target_facts = export_facts(store)
            for fact in target_facts:
                self.assertTrue({"id", "content", "source", "category", "status",
                                 "t_valid", "entities"} <= set(fact))

            plan = plan_merge(target_facts, source_facts)
            self.assertEqual(len(plan["supersede"]), 1)
            self.assertEqual(len(plan["add"]), 1)
            self.assertEqual(plan["conflicts"], [])

            summary = apply_plan(store, plan)
            self.assertEqual(summary["added"], 1)
            self.assertEqual(summary["superseded"], 1)
            self.assertEqual(summary["errors"], [])

            merged = export_facts(store)
            contents = {f["content"] for f in merged}
            self.assertIn("Casey runs Debian 13", contents)
            self.assertIn("Vultr hosts the relay box", contents)
            self.assertNotIn("Casey runs Debian 12", contents)  # superseded -> inactive


if __name__ == "__main__":
    unittest.main()
