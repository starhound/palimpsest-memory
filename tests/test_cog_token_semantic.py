"""Opt-in nonlexical candidate discovery for cog_token.bounded_search (offline).

A concept encoder gives synonyms the same vector, so zero-overlap queries can be
tested without the model.  Covers: opt-in default, physical reads, revision
filtering before ranking/limit, scope, transactional cleanup, determinism,
fail-closed fallback and abstention.
"""

import sqlite3
import unittest

from palimpsest import cog_token as ct

SCOPE = ("ns", "ws", "alice")
OTHER = ("ns", "ws", "bob")
DIM = 24
CONCEPTS = {  # concept -> words (synonym sets share a vector)
    "boat": "ferry boat ship vessel",
    "leave": "leaves departs sails",
    "dawn": "dawn morning sunrise",
    "db": "postgres database relational engine",
    "food": "peanuts shellfish foods eating",
    "bill": "invoice bill overdue unpaid",
    "seat": "window seat sit",
    "key": "passcode code password credential",
    "pet": "cat dog pet animal",
    "rent": "lease rent premises office",
}


def _vec(seed):
    import hashlib
    raw = hashlib.sha256(seed.encode()).digest()
    return [(b - 127.5) / 127.5 for b in raw[:DIM]]


WORD = {w: _vec(c) for c, ws in CONCEPTS.items() for w in ws.split()}
COMMON = _vec("common-offset")


class ConceptEncoder(ct.Encoder):
    name = "concept-test"
    dim = DIM
    max_tokens = 64

    def __init__(self):
        self.fingerprint = f"concept-test|dim={DIM}"

    def encode(self, texts):
        out = []
        for text in texts:
            words = ["[CLS]", *[w.strip(".?,").lower() for w in text.split()], "[SEP]"]
            vecs = []
            for w in words:
                base = WORD.get(w) or _vec("w:" + w)
                vecs.append([2.0 * c + b for c, b in zip(COMMON, base, strict=True)])  # shared offset: anisotropic
            out.append(ct.TokenEncoding(words, vecs, [1] * len(words), [1] + [0] * (len(words) - 2) + [1]))
        return out


def rec(i, content, rev="r1"):
    return {"id": i, "revision": rev, "content": content}


def corpus():
    docs = [rec(f"f{i:03d}", f"filler{i} zq{i} unrelated note {i}") for i in range(60)]
    docs += [
        rec("ferry", "the ferry leaves at dawn"),
        rec("bill", "invoice overdue by nine days"),
        rec("pet", "cat needs shots"),
        rec("lease", "office lease expires march"),
    ]
    return docs


class Base(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        ct.register_encoder("concept-test", ConceptEncoder())
        self.docs = corpus()
        self.live = {d["id"]: d for d in self.docs}
        self.resolved = []

    def tearDown(self):
        self.db.close()

    def index(self, records=None, scope=SCOPE, semantic=True):
        p = {"records": records or self.docs, "encoder": "concept-test"}
        if semantic:
            p["semantic"] = True
        r = ct.dispatch(self.db, scope, "index", p)
        self.assertTrue(r["ok"], r)
        return r

    def resolve(self, ids):
        self.resolved.append(list(ids))
        return [self.live[i] for i in ids if i in self.live]

    def search(self, query, scope=SCOPE, **extra):
        return ct.bounded_search(
            self.db, scope, {"query": query, "encoder": "concept-test", **extra}, self.resolve
        )

    def rows(self, table, scope=SCOPE):
        return self.db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE namespace=? AND workspace=? AND principal=?", scope
        ).fetchone()[0]


class Discovery(Base):
    QUERY = "boat sail morning"  # shares no content word with the memory

    def test_default_is_lexical_and_misses_zero_overlap(self):
        self.index()
        res = self.search(self.QUERY)
        self.assertNotIn("ferry", {r["ref"]["id"] for r in res["results"]})
        self.assertEqual(res["semantic"]["status"], "off")

    def test_opt_in_finds_zero_overlap_memory(self):
        self.index()
        res = self.search(self.QUERY, semantic=True)
        self.assertEqual(res["results"][0]["ref"]["id"], "ferry")
        self.assertEqual(res["semantic"]["status"], "used")
        self.assertLessEqual(res["candidates"], 10)
        self.assertLessEqual(len(res["results"]), 5)

    def test_other_concepts(self):
        self.index()
        for q, want in (("which unpaid bill", "bill"), ("which animal", "pet"), ("rent premises", "lease")):
            self.assertEqual(self.search(q, semantic=True)["results"][0]["ref"]["id"], want, q)

    def test_not_built_falls_back_to_lexical_and_says_so(self):
        self.index(semantic=False)
        res = self.search(self.QUERY, semantic=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["semantic"]["status"], "not_built")
        self.assertNotIn("ferry", {r["ref"]["id"] for r in res["results"]})

    def test_invalid_flag(self):
        self.index()
        self.assertEqual(self.search("x", semantic="yes")["error"], "invalid_argument")
        r = ct.dispatch(self.db, SCOPE, "index", {"records": self.docs, "encoder": "concept-test", "semantic": 1})
        self.assertEqual(r["error"], "invalid_argument")

    def test_deterministic_build(self):
        self.index()
        a = self.db.execute(f"SELECT cell, doc_id, summary FROM {ct.TABLE_SEM} ORDER BY 1,2").fetchall()
        db2 = sqlite3.connect(":memory:")
        self.addCleanup(db2.close)
        ct.dispatch(db2, SCOPE, "index", {"records": list(reversed(self.docs)), "encoder": "concept-test", "semantic": True})
        b = db2.execute(f"SELECT cell, doc_id, summary FROM {ct.TABLE_SEM} ORDER BY 1,2").fetchall()
        self.assertEqual(a, b)


class Abstention(Base):
    def test_abstain_requires_semantic_and_boolean(self):
        self.index()
        self.assertEqual(self.search("boat sail", abstain=True)["error"], "invalid_argument")
        self.assertEqual(self.search("boat sail", semantic=True, abstain="y")["error"], "invalid_argument")

    def test_rule_returns_or_rejects_on_frozen_constants(self):
        from unittest import mock

        self.index()
        with mock.patch.object(ct, "SEM_ABSTAIN_TAU", -10.0):
            res = self.search("boat sail morning", semantic=True, abstain=True)
        self.assertFalse(res["abstained"])
        self.assertEqual(res["results"][0]["ref"]["id"], "ferry")
        with mock.patch.object(ct, "SEM_ABSTAIN_TAU", 10.0):
            res = self.search("boat sail morning", semantic=True, abstain=True)
        self.assertTrue(res["abstained"])
        self.assertEqual(res["results"], [])

    def test_absent_flag_leaves_response_shape_unchanged(self):
        self.index()
        self.assertNotIn("abstained", self.search("boat sail morning", semantic=True))

    def test_not_built_fails_closed(self):
        from unittest import mock

        self.index(semantic=False)
        with mock.patch.object(ct, "SEM_ABSTAIN_TAU", -10.0):
            res = self.search("filler7", semantic=True, abstain=True)
        self.assertEqual(res["results"], [])  # no summary cosine -> cannot prove support


class PhysicalReads(Base):
    def test_no_full_scan_one_vector_statement(self):
        self.index()
        total = ct.dispatch(self.db, SCOPE, "status", {})["usage"]["vector_bytes"]
        statements = []
        self.db.set_trace_callback(statements.append)
        res = self.search("which unpaid bill", semantic=True)
        self.db.set_trace_callback(None)
        vec = [s for s in statements if ct.TABLE_VEC in s and s.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(vec), 1)
        self.assertEqual(len(self.resolved), 1)
        self.assertLessEqual(len(self.resolved[0]), 10)
        self.assertLess(res["scanned_vector_bytes"], total)
        self.assertLessEqual(res["semantic"]["summary_rows"], ct.SEM_MAX_ROWS)
        self.assertLessEqual(res["semantic"]["cells_probed"], ct.SEM_NPROBE)
        for sql in statements:  # the summary read also never scans the whole table
            if f"FROM {ct.TABLE_SEM} s" in sql and sql.lstrip().upper().startswith("SELECT"):
                self.assertIn("LIMIT", sql.upper())

    def test_semantic_slots_bounded_and_merged_with_lexical(self):
        self.index()
        res = self.search("filler7 unpaid bill", semantic=True)
        ids = {r["ref"]["id"] for r in res["results"]}
        self.assertIn("f007", ids)  # lexical candidate survives
        self.assertIn("bill", ids)  # semantic candidate added
        self.assertLessEqual(res["candidates"], 10)
        self.assertLessEqual(res["semantic"]["candidates"], ct.SEM_SLOTS)


class Authorization(Base):
    def test_unauthorized_closest_docs_cannot_crowd_out_visible(self):
        revoked = [rec(f"rv{i}", "the ferry leaves at dawn", "r1") for i in range(12)]
        docs = self.docs + revoked
        self.index(docs)
        visible = [d for d in docs if not d["id"].startswith("rv")]
        res = ct.dispatch(
            self.db, SCOPE, "search_bounded",
            {"query": "boat sail morning", "records": visible,
             "encoder": "concept-test", "semantic": True},
        )
        self.assertEqual(res["results"][0]["ref"]["id"], "ferry")
        self.assertEqual(res["excluded"]["stale_count"] + res["excluded"]["not_live_count"], 0)
        self.assertFalse(any(r["ref"]["id"].startswith("rv") for r in res["results"]))

    def test_stale_revision_filtered_before_ranking(self):
        self.index()
        changed = [dict(d, revision="r2") if d["id"] == "ferry" else d for d in self.docs]
        res = ct.dispatch(
            self.db, SCOPE, "search_bounded",
            {"query": "boat sail morning", "records": changed, "encoder": "concept-test", "semantic": True},
        )
        self.assertNotIn("ferry", {r["ref"]["id"] for r in res["results"]})

    def test_callback_resolution_revalidates(self):
        self.index()
        del self.live["ferry"]
        res = self.search("boat sail morning", semantic=True)
        self.assertNotIn("ferry", {r["ref"]["id"] for r in res["results"]})
        self.assertTrue(res["needs_cleanup"])

    def test_scope_isolation(self):
        self.index()
        self.index([rec("ferry", "ferry leaves dawn", "r9")], scope=OTHER)
        res = self.search("boat sail morning", semantic=True)
        self.assertEqual([r["ref"]["revision"] for r in res["results"] if r["ref"]["id"] == "ferry"], ["r1"])
        self.assertEqual(self.rows(ct.TABLE_SEM, OTHER), 1)


class Cleanup(Base):
    def test_summaries_removed_with_documents(self):
        self.index()
        n = self.rows(ct.TABLE_SEM)
        self.assertEqual(n, len(self.docs))
        ct.dispatch(self.db, SCOPE, "remove", {"refs": [{"id": "ferry", "revision": "r1"}]})
        self.assertEqual(self.rows(ct.TABLE_SEM), n - 1)
        ct.dispatch(self.db, SCOPE, "cleanup", {"records": [d for d in self.docs if d["id"] != "bill"],
                                              "authoritative_full": True})
        self.assertEqual(self.rows(ct.TABLE_SEM), self.rows(ct.TABLE_DOC))

    def test_reindexed_document_gets_new_summary_only(self):
        self.index()
        new = rec("ferry", "cat dog pet animal", "r2")
        self.live["ferry"] = new
        self.index([new])
        self.assertEqual(self.rows(ct.TABLE_SEM), len(self.docs))
        res = self.search("which animal", semantic=True)
        self.assertIn({"id": "ferry", "revision": "r2"}, [r["ref"] for r in res["results"]])
        self.assertNotIn(("ferry", "r1"), {(r["ref"]["id"], r["ref"]["revision"]) for r in res["results"]})

    def test_rollback_leaves_no_summaries(self):
        self.db.isolation_level = None
        self.db.execute("BEGIN")
        self.index()
        self.db.execute("ROLLBACK")
        for table in (ct.TABLE_SEM, ct.TABLE_SEMMETA):
            try:
                n = self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.OperationalError:
                n = 0
            self.assertEqual(n, 0)

    def test_quota_eviction_removes_summaries(self):
        self.index()
        r = ct.dispatch(self.db, SCOPE, "index",
                        {"records": [rec("n1", "new thing"), rec("n2", "other thing")],
                         "encoder": "concept-test", "semantic": True, "max_docs": 20})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.rows(ct.TABLE_SEM), self.rows(ct.TABLE_DOC))

    def test_encoder_change_is_not_built(self):
        self.index()
        self.db.execute(f"UPDATE {ct.TABLE_SEMMETA} SET fingerprint='other'")
        res = self.search("boat sail morning", semantic=True)
        self.assertEqual(res["semantic"]["status"], "not_built")


class Incremental(Base):
    def test_new_documents_join_existing_partitions(self):
        self.index()
        extra = rec("late", "vessel sails sunrise")
        self.live["late"] = extra
        self.index([extra])
        res = self.search("which database engine", semantic=True)
        self.assertTrue(res["ok"])
        res = self.search("ferry departs morning", semantic=True)
        self.assertIn("late", {r["ref"]["id"] for r in res["results"]})

    def test_retrain_when_corpus_doubles(self):
        self.index(self.docs[:20])
        k0 = self.db.execute(f"SELECT n_cells FROM {ct.TABLE_SEMMETA}").fetchone()[0]
        self.index(self.docs)
        meta = self.db.execute(f"SELECT trained_docs FROM {ct.TABLE_SEMMETA}").fetchone()[0]
        self.assertEqual(meta, len(self.docs))
        self.assertGreaterEqual(
            self.db.execute(f"SELECT n_cells FROM {ct.TABLE_SEMMETA}").fetchone()[0], k0
        )


if __name__ == "__main__":
    unittest.main()
