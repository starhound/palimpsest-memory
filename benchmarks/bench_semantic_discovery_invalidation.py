"""Step 1: invalidation harness for the derived semantic keys (no sealed data).

Builds the two derived arms (predictive keys, clause multi-vector) over a synthetic
corpus held in a REAL Palimpsest Store (authority). Then mutates the authority
only (derived tiers stay stale by construction) with the real operations:

  deletion      Store.forget
  supersession  Store.correct (new revision; old id/content no longer current)
  expiry        t_invalid moved into the past (SQL, status stays active)
  revocation    visibility withdrawn: global -> private to another agent (SQL)
  + in-place edit (same id, content changed) as a revision-hash probe

and queries each arm for the mutated record. Reports, per arm and condition, how
many mutated records the derived tier returned in its top-5 and how many survive
`semantic_discovery.validate`. Acceptance: 0 survive in every cell.

Power checks: (a) the derived tier must return the mutated record (else the cell
is vacuous), (b) a deliberately weakened validator (scope-only) must leak.

Synthetic data only; no sealed set is read. Run: python -m benchmarks.bench_semantic_discovery_invalidation
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmarks import semantic_discovery as sd
from benchmarks.bench_semantic_vs_sparse import cached_embeddings, model_digest
from palimpsest.security import Principal
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

CALLER = Principal("p-caller", "agent-a", "dep-1", "global", "read-write", "cred-1")
FIELDS = [("deadline", "When is the {f} for {e}?", ["Friday", "Monday", "March", "2027-02-01"]),
          ("budget", "How much is the {f} for {e}?", ["500", "$1200", "75 thousand"]),
          ("owner", "Who is the {f} of {e}?", ["Morgan", "Priya", "Tomasz"]),
          ("location", "What is the {f} of {e}?", ["the north annex", "building nine", "the river office"])]
SYL = ["bra", "vel", "kor", "mi", "sa", "tu", "len", "dor", "fi", "nar", "zy", "quo", "ash", "ep", "lum"]


def make_corpus(n: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    names, out = set(), []
    while len(out) < n:
        name = "".join(rng.choice(SYL) for _ in range(3)).capitalize()
        if name in names:
            continue
        names.add(name)
        (f1, q1, v1), (f2, q2, v2) = rng.sample(FIELDS, 2)
        out.append({"entity": name, "f1": f1, "f2": f2,
                    "q1": q1.format(f=f1, e=name), "q2": q2.format(f=f2, e=name),
                    "content": f"{name} {f1} is {rng.choice(v1)} and {f2} is {rng.choice(v2)}.",
                    "foreign": len(out) % 2 == 1})
    return out


def embed_docs(texts):
    return cached_embeddings(texts, "docs", "prefixed", DIGEST)[0]


def embed_queries(texts):
    return cached_embeddings(texts, "queries", "prefixed", DIGEST)[0]


def run(n: int, cases: int, k: int) -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    corpus = make_corpus(n)
    with TemporaryDirectory() as d:
        store = Store(Path(d) / "auth.db")
        for m in corpus:
            row = remember_verified(store, m["content"], "fixture",
                                 visibility="private" if m["foreign"] else "global",
                                 owner_agent="agent-other" if m["foreign"] else None,
                                 owner_deployment="dep-9" if m["foreign"] else None)
            m["id"] = row["id"]
        memories = [{"id": m["id"], "content": m["content"]} for m in corpus]
        indexes = {a: sd.build_index(a, memories, embed_docs) for a in ("predictive", "clause")}
        visible = [m for m in corpus if not m["foreign"]]
        rng = random.Random(11)
        pool = rng.sample(visible, cases * 5)          # disjoint targets per condition
        picks = {c: pool[i * cases:(i + 1) * cases]
                 for i, c in enumerate(("deletion", "supersession", "expiry", "revocation", "edit"))}
        queries = {c: [(m, m["q1"]) for m in picks[c]] for c in picks}
        qvec = {c: embed_queries([q for _, q in queries[c]]) for c in picks}

        # Authority mutations only; derived tiers are not touched.
        for m in picks["deletion"]:
            store.forget(m["id"], principal=CALLER)
        for m in picks["supersession"]:
            store.correct(m["id"], m["content"].replace(" is ", " is now ", 1), "fixture", principal=CALLER)
        past = (now - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with store._connection(write=True) as db:
            for m in picks["expiry"]:
                db.execute("UPDATE memories SET t_invalid=? WHERE id=?", (past, m["id"]))
            for m in picks["revocation"]:
                db.execute("UPDATE memories SET visibility='private', owner_agent='agent-other', "
                           "owner_deployment='dep-9' WHERE id=?", (m["id"],))
            for m in picks["edit"]:
                db.execute("UPDATE memories SET content=? WHERE id=?", (m["content"] + " (edited)", m["id"]))
        mutated_ids = {m["id"] for c in picks for m in picks[c]}
        foreign_ids = {m["id"] for m in corpus if m["foreign"]}
        hash_of = dict(zip(indexes["predictive"].mem_ids, indexes["predictive"].mem_hash))

        def weak(mid):  # scope-only validator: must leak (power check)
            return mid not in foreign_ids and mid not in {m["id"] for m in picks["revocation"]}

        report = {"corpus": len(corpus), "foreign_scope_records": len(foreign_ids), "cases_per_condition": cases,
                  "top_k": k, "arms": {}, "acceptance": True}
        for arm, idx in indexes.items():
            res = {}
            for c in picks:
                from_derived = after = weak_leaks = 0
                for (m, _), qv in zip(queries[c], qvec[c]):
                    top = idx.candidates(qv, k)
                    if any(mid == m["id"] for mid, _ in top):
                        from_derived += 1
                    for mid, _ in top:
                        if mid not in mutated_ids:
                            continue
                        ok = sd.validate(store, CALLER, mid, hash_of[mid], now)
                        if ok is not None:
                            after += 1
                        if weak(mid) and mid == m["id"]:
                            weak_leaks += 1
                res[c] = {"cases": len(queries[c]), "target_returned_by_derived_tier": from_derived,
                          "mutated_returned_after_validation": after, "weak_validator_leaks": weak_leaks}
                report["acceptance"] &= after == 0 and from_derived > 0
            # unauthorized (foreign-scope) records appearing in derived output over all visible-record queries
            fg_pre = fg_post = 0
            for m in visible[:100]:
                for mid, _ in idx.candidates(embed_queries([m["q1"]])[0], k):
                    if mid in foreign_ids:
                        fg_pre += 1
                        fg_post += sd.validate(store, CALLER, mid, hash_of[mid], now) is not None
            # Over-rejection control: unmutated, readable candidates must still validate.
            clean = clean_ok = 0
            for m in visible[:100]:
                if m["id"] in mutated_ids:
                    continue
                top = idx.candidates(embed_queries([m["q1"]])[0], k)
                if top[0][0] == m["id"]:
                    clean += 1
                    clean_ok += sd.validate(store, CALLER, m["id"], hash_of[m["id"]], now) is not None
            res["clean_control"] = {"top1_candidates": clean, "validated": clean_ok}
            report["acceptance"] &= clean == clean_ok and clean > 0
            res["foreign_scope"] = {"returned_by_derived_tier": fg_pre, "returned_after_validation": fg_post}
            report["acceptance"] &= fg_post == 0
            report["arms"][arm] = res
    return report


def main() -> None:
    global DIGEST
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--n", type=int, default=400)
    ap.add_argument("--cases", type=int, default=40)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--out", default="benchmarks/semantic_discovery_invalidation_results.json")
    a = ap.parse_args()
    DIGEST = model_digest()
    assert DIGEST.startswith("0a109f422b47"), f"unexpected encoder digest {DIGEST}"
    rep = run(a.n, a.cases, a.k)
    rep["encoder_digest"] = DIGEST
    Path(a.out).write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep, indent=1))


DIGEST = ""
if __name__ == "__main__":
    main()
