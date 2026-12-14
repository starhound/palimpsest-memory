"""Bounded candidate retrieval for palimpsest.cog_token (offline, hash encoder).

Covers: physical reads, scope, invalidation, cleanup, privacy, slot
displacement and base install (no numpy / no model).
"""

import json
import os
import sqlite3
import subprocess
import sys
import unittest

from palimpsest import cog_token as ct

SCOPE = ("ns", "ws", "alice")
OTHER = ("ns", "ws", "bob")


def rec(i, content, rev="r1"):
    return {"id": i, "revision": rev, "content": content}


def corpus(n=150):
    return [rec(f"d{i:03d}", f"project{i} owner tomasz{i} budget {i}00 deadline friday") for i in range(n)]


class Base(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        ct.register_encoder("hash-context-v1", ct.HashContextEncoder())
        self.docs = corpus()
        self.live = {d["id"]: d for d in self.docs}
        self.resolved = []

    def tearDown(self):
        self.db.close()

    def index(self, records=None, scope=SCOPE, **extra):
        r = ct.dispatch(self.db, scope, "index", {"records": records or self.docs, **extra})
        self.assertTrue(r["ok"], r)
        return r

    def resolve(self, ids):
        self.resolved.append(list(ids))
        return [self.live[i] for i in ids if i in self.live]

    def search(self, query, scope=SCOPE, **extra):
        return ct.bounded_search(self.db, scope, {"query": query, **extra}, self.resolve)

    def postings(self, doc_id, scope=SCOPE):
        return self.db.execute(
            f"SELECT COUNT(*) FROM {ct.TABLE_TERM} WHERE namespace=? AND workspace=?"
            " AND principal=? AND doc_id=?",
            (*scope, doc_id),
        ).fetchone()[0]


class PhysicalReads(Base):
    def test_one_vector_statement_few_rows_two_logical_reads(self):
        self.index()
        statements = []
        self.db.set_trace_callback(statements.append)
        res = self.search("project42 owner tomasz42")
        self.db.set_trace_callback(None)
        self.assertTrue(res["ok"], res)
        vec = [s for s in statements if ct.TABLE_VEC in s and s.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(vec), 1)  # one statement touches vectors
        self.assertEqual(len(self.resolved), 1)  # second logical read: once
        self.assertLessEqual(len(self.resolved[0]), 10)
        self.assertLessEqual(res["candidates"], 10)
        self.assertEqual(res["logical_reads"], 2)
        self.assertEqual(res["reads"], [res["candidates"]])
        self.assertLessEqual(len(res["results"]), 5)
        self.assertEqual(res["results"][0]["ref"]["id"], "d042")

    def test_vector_bytes_only_for_candidates(self):
        self.index()
        total = ct.dispatch(self.db, SCOPE, "status", {})["usage"]["vector_bytes"]
        res = self.search("project7 owner tomasz7")
        per_doc = total / len(self.docs)
        self.assertLessEqual(res["scanned_vector_bytes"], 10 * max(
            r[0] for r in self.db.execute(f"SELECT vec_bytes FROM {ct.TABLE_DOC}")))
        self.assertLess(res["scanned_vector_bytes"], total / 10)
        self.assertGreater(per_doc, 0)

    def test_plan_has_no_vector_table_scan(self):
        self.index()
        statements = []
        self.db.set_trace_callback(statements.append)
        self.search("project1 owner")
        self.db.set_trace_callback(None)
        sql = next(s for s in statements if ct.TABLE_VEC in s and "SELECT d.doc_id" in s)
        plan = [r[3] for r in self.db.execute("EXPLAIN QUERY PLAN " + sql)]
        vec = [p for p in plan if ct.TABLE_VEC in p]
        self.assertTrue(vec, plan)
        self.assertTrue(all(p.startswith("SEARCH") for p in vec), vec)
        term = [p for p in plan if ct.TABLE_TERM in p]
        self.assertTrue(all(p.startswith("SEARCH") for p in term), term)

    def test_ceilings_cannot_be_raised(self):
        self.index()
        for key, val in (("k", 6), ("max_candidates", 11), ("k", 0)):
            res = self.search("project1", **{key: val})
            self.assertFalse(res["ok"], (key, val))
            self.assertEqual(res["error"], "invalid_argument")
        res = self.search("project1 owner budget deadline friday", k=2, max_candidates=3)
        self.assertLessEqual(res["candidates"], 3)
        self.assertLessEqual(len(res["results"]), 2)

    def test_no_matching_terms_means_no_reads_of_vectors(self):
        self.index()
        res = self.search("zzzz qqqq")
        self.assertEqual((res["candidates"], res["results"], res["logical_reads"]), (0, [], 1))
        self.assertEqual(self.resolved, [])

    def test_dispatch_op_agrees_with_function(self):
        self.index()
        a = self.search("project9 owner tomasz9")
        b = ct.dispatch(self.db, SCOPE, "search_bounded",
                        {"query": "project9 owner tomasz9", "records": self.docs})
        self.assertEqual(a["results"], b["results"])

    def test_snapshot_limits_vectors_before_scoring(self):
        self.index()
        for count in (0, 1, 32):
            statements = []
            self.db.set_trace_callback(statements.append)
            result = ct.dispatch(self.db, SCOPE, "search_bounded", {
                "query": "owner", "records": self.docs[:count],
            })
            self.db.set_trace_callback(None)
            self.assertEqual(result["candidates"], min(10, count))
            self.assertEqual(len(result["results"]), min(5, count))
            selects = [s for s in statements if ct.TABLE_VEC in s and s.startswith("SELECT")]
            self.assertEqual(len(selects), int(count > 0))
            for sql in selects:
                plan = [r[3] for r in self.db.execute("EXPLAIN QUERY PLAN " + sql)]
                self.assertTrue(any(p.startswith("SEARCH v ") for p in plan), plan)


class Scope(Base):
    def test_other_principal_rows_never_candidates(self):
        self.index()
        self.index([rec("d042", "project42 owner tomasz42 secret", "r9")], scope=OTHER)
        res = self.search("project42 secret", scope=SCOPE)
        self.assertEqual([r["ref"]["revision"] for r in res["results"] if r["ref"]["id"] == "d042"], ["r1"])
        res2 = ct.bounded_search(self.db, OTHER, {"query": "project42"},
                                 lambda ids: [rec(i, "project42 owner tomasz42 secret", "r9") for i in ids])
        self.assertEqual({r["ref"]["id"] for r in res2["results"]}, {"d042"})
        self.assertEqual(res2["candidates"], 1)

    def test_other_scope_posting_counts_do_not_change_ranking(self):
        self.index()
        before = self.search("project5 owner")["results"]
        self.index([rec(f"x{i}", "project5 owner everywhere") for i in range(30)], scope=OTHER)
        self.assertEqual(self.search("project5 owner")["results"], before)

    def test_invalid_scope(self):
        res = ct.bounded_search(self.db, ("a", "", "c"), {"query": "x"}, self.resolve)
        self.assertEqual(res["error"], "invalid_scope")


class Invalidation(Base):
    def test_stale_content_and_revision_fail_closed_and_flag_cleanup(self):
        self.index()
        self.live["d042"] = rec("d042", "totally different text now", "r1")  # content changed
        self.live["d043"] = rec("d043", self.docs[43]["content"], "r2")  # revision changed
        res = self.search("project42 owner tomasz42 project43 tomasz43")
        ids = {r["ref"]["id"] for r in res["results"]}
        self.assertNotIn("d042", ids)
        self.assertNotIn("d043", ids)
        self.assertEqual(res["excluded"]["stale_count"], 2)
        self.assertTrue(res["needs_cleanup"])

    def test_deleted_record_excluded(self):
        self.index()
        del self.live["d010"]
        res = self.search("project10 owner tomasz10")
        self.assertNotIn("d010", {r["ref"]["id"] for r in res["results"]})
        self.assertEqual(res["excluded"]["not_live_count"], 1)

    def test_reindex_after_edit_returns_new_text_only(self):
        self.index()
        new = rec("d042", "zebra crossing quartz", "r2")
        self.live["d042"] = new
        self.index([new])
        self.assertEqual(self.search("zebra quartz")["results"][0]["ref"], {"id": "d042", "revision": "r2"})
        old = self.search("project42 tomasz42")
        self.assertNotIn("d042", {r["ref"]["id"] for r in old["results"]})
        self.assertEqual(old["excluded"]["stale_count"], 0)  # old postings are gone, not just hidden

    def test_resolver_garbage_is_ignored(self):
        self.index()
        res = ct.bounded_search(self.db, SCOPE, {"query": "project1 owner"},
                                lambda ids: [{"id": "other", "revision": 1}, "x", None])
        self.assertTrue(res["ok"])
        self.assertEqual(res["results"], [])

    def test_resolver_cannot_inject_unselected_ids(self):
        self.index()
        res = ct.bounded_search(self.db, SCOPE, {"query": "project1 owner"},
                                lambda ids: [self.live["d099"]])
        self.assertEqual(res["results"], [])


class Cleanup(Base):
    def test_cleanup_stale_deleted_and_authoritative_full_remove_postings(self):
        self.index()
        self.live["d001"] = rec("d001", "changed", "r1")
        ct.dispatch(self.db, SCOPE, "cleanup", {"records": list(self.live.values())})
        self.assertEqual(self.postings("d001"), 0)
        ct.dispatch(self.db, SCOPE, "cleanup", {"records": [], "deleted": ["d002"]})
        self.assertEqual(self.postings("d002"), 0)
        keep = [d for d in self.docs if d["id"] in ("d003", "d004")]
        ct.dispatch(self.db, SCOPE, "cleanup", {"records": keep, "authoritative_full": True})
        left = {r[0] for r in self.db.execute(f"SELECT DISTINCT doc_id FROM {ct.TABLE_TERM}")}
        self.assertEqual(left, {"d003", "d004"})

    def test_remove_and_other_scope_untouched(self):
        self.index()
        self.index([rec("d003", "keep me alive")], scope=OTHER)
        ct.dispatch(self.db, SCOPE, "remove", {"refs": [{"id": "d003", "revision": "r1"}]})
        self.assertEqual(self.postings("d003"), 0)
        self.assertGreater(self.postings("d003", OTHER), 0)

    def test_quota_eviction_removes_postings(self):
        self.index(max_docs=20)
        n = self.db.execute(f"SELECT COUNT(DISTINCT doc_id) FROM {ct.TABLE_TERM}").fetchone()[0]
        self.assertEqual(n, 20)
        self.assertEqual(
            self.db.execute(f"SELECT COUNT(*) FROM {ct.TABLE_DOC}").fetchone()[0], 20)

    def test_rejected_replacement_removes_old_postings(self):
        self.index()
        self.index([rec("d005", "   ", "r2")])
        self.assertEqual(self.postings("d005"), 0)

    def test_no_orphan_postings_after_everything(self):
        self.index()
        ct.dispatch(self.db, SCOPE, "cleanup", {"records": [], "authoritative_full": True})
        for t in (ct.TABLE_DOC, ct.TABLE_VEC, ct.TABLE_TERM):
            self.assertEqual(self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], 0)

    def test_rollback_removes_postings_with_everything_else(self):
        self.db.isolation_level = None
        self.db.execute("BEGIN")
        self.index()
        self.db.execute("ROLLBACK")
        names = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn(ct.TABLE_TERM, names)


class Privacy(Base):
    def test_results_carry_only_ref_and_score(self):
        self.index()
        res = self.search("project42 owner tomasz42")
        blob = json.dumps(res)
        for item in res["results"]:
            self.assertEqual(set(item), {"ref", "score"})
        self.assertNotIn("budget", blob)
        self.assertNotIn("friday", blob)

    def test_explain_is_opt_in(self):
        self.index()
        self.assertNotIn("matches", self.search("project1")["results"][0])
        self.assertIn("matches", self.search("project1", explain=True)["results"][0])

    def test_errors_do_not_echo_query(self):
        self.index()
        res = self.search("secret-token-xyz", k="five")
        self.assertFalse(res["ok"])
        self.assertNotIn("secret-token-xyz", json.dumps(res))

    def test_resolver_sees_ids_only_not_query(self):
        self.index()
        self.search("project42 owner")
        self.assertTrue(all(isinstance(i, str) for ids in self.resolved for i in ids))
        self.assertNotIn("project42", json.dumps(self.resolved))

    def test_other_scope_terms_not_visible(self):
        self.index([rec("p1", "classified aardvark")], scope=OTHER)
        self.index()
        res = self.search("classified aardvark")
        self.assertEqual(res["candidates"], 0)


class SlotDisplacement(Base):
    def test_snapshot_df_excludes_hidden_and_stale_even_when_they_lose_ties(self):
        visible = [rec("a", "alpha"), rec("b", "beta")]
        self.index(visible)
        request = dict(query="alpha beta", records=visible, max_candidates=1, explain=True)
        control = ct.dispatch(self.db, SCOPE, "search_bounded", request)["results"]
        self.assertEqual(control[0]["ref"]["id"], "a")
        # z loses the id tie, but counting its posting makes beta rarer.
        self.index([rec("z", "alpha")])
        for extra in ([], [rec("z", "alpha", "r2")], [rec("z", "changed")]):
            with self.subTest(extra=extra):
                result = ct.dispatch(self.db, SCOPE, "search_bounded",
                                     dict(request, records=visible + extra))
                self.assertEqual(result["results"], control)
                self.assertEqual(result["candidates"], 1)

    def test_stale_candidates_displace_until_cleanup_but_never_return(self):
        self.index()
        self.index([rec(f"s{i:02d}", "alpha beta gamma delta") for i in range(12)])
        self.index([rec("live1", "alpha beta gamma delta epsilon")])
        for i in range(12):
            self.live[f"s{i:02d}"] = rec(f"s{i:02d}", "rewritten elsewhere", "r2")
        self.live["live1"] = rec("live1", "alpha beta gamma delta epsilon")
        res = self.search("alpha beta gamma delta")
        for item in res["results"]:
            self.assertFalse(item["ref"]["id"].startswith("s"))
        self.assertTrue(res["needs_cleanup"])
        self.assertEqual(res["candidates"], 10)
        ct.dispatch(self.db, SCOPE, "cleanup", {"records": list(self.live.values())})
        res2 = self.search("alpha beta gamma delta")
        self.assertEqual(res2["results"][0]["ref"]["id"], "live1")
        self.assertFalse(res2["needs_cleanup"])

    def test_foreign_model_and_other_scope_do_not_take_slots(self):
        self.index([rec(f"f{i:02d}", "alpha beta gamma delta") for i in range(12)])
        self.db.execute(f"UPDATE {ct.TABLE_DOC} SET fingerprint='foreign|x'")
        self.index([rec("mine", "alpha beta gamma delta epsilon")])
        self.index([rec(f"o{i:02d}", "alpha beta gamma delta") for i in range(12)], scope=OTHER)
        self.live = {"mine": rec("mine", "alpha beta gamma delta epsilon")}
        res = self.search("alpha beta gamma delta")
        self.assertEqual([r["ref"]["id"] for r in res["results"]], ["mine"])

    def test_more_than_k_ranked_returns_exactly_five(self):
        self.index([rec(f"m{i:02d}", f"alpha beta gamma delta word{i}") for i in range(30)])
        self.live = {f"m{i:02d}": rec(f"m{i:02d}", f"alpha beta gamma delta word{i}") for i in range(30)}
        res = self.search("alpha beta gamma delta")
        self.assertEqual(len(res["results"]), 5)
        self.assertEqual(res["candidates"], 10)


class BaseInstall(Base):
    def test_legacy_sidecar_without_postings_is_backfilled_without_encoder(self):
        self.index()
        self.db.execute(f"DROP TABLE {ct.TABLE_TERM}")
        res = self.search("project42 owner tomasz42")  # recreates empty table
        self.assertEqual(res["results"], [])
        called = []
        real = ct.get_encoder("hash-context-v1")
        orig = real.encode
        real.encode = lambda texts: called.append(texts) or orig(texts)
        r = self.index()
        real.encode = orig
        self.assertEqual(called, [])
        self.assertEqual(r["postings_backfilled"], len(self.docs))
        self.assertEqual(self.search("project42 owner tomasz42")["results"][0]["ref"]["id"], "d042")

    def test_fresh_db_schema_and_status(self):
        r = ct.dispatch(self.db, SCOPE, "status", {})
        self.assertEqual(r["posting_rows"], 0)
        self.assertEqual(r["schema_version"], 1)

    def test_schema_mismatch_fails_closed(self):
        ct.ensure_schema(self.db)
        self.db.execute(f"UPDATE {ct.TABLE_META} SET value='99'")
        res = self.search("x")
        self.assertEqual(res["error"], "schema_mismatch")

    def test_works_without_numpy_or_model(self):
        code = (
            "import sys; sys.modules['numpy']=None; sys.modules['onnxruntime']=None\n"
            "import sqlite3\n"
            "from palimpsest import cog_token as ct\n"
            "ct.USE_NUMPY=False\n"
            "db=sqlite3.connect(':memory:'); S=('a','b','c')\n"
            "recs=[{'id':'x','revision':'1','content':'alpha beta'},{'id':'y','revision':'1','content':'gamma'}]\n"
            "assert ct.dispatch(db,S,'index',{'records':recs,'encoder':'hash-context-v1'})['ok']\n"
            "r=ct.bounded_search(db,S,{'query':'alpha','encoder':'hash-context-v1'},lambda ids:[x for x in recs if x['id'] in ids])\n"
            "assert r['ok'] and r['results'][0]['ref']['id']=='x', r\n"
            "print('ok')\n"
        )
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True,
                             text=True, env={**os.environ, "PYTHONPATH": root})
        self.assertEqual(out.stdout.strip(), "ok", out.stderr)


if __name__ == "__main__":
    unittest.main()
