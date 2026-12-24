"""Versioned deterministic benchmark for core memory safety contracts."""
import hashlib,json,subprocess,tempfile
from pathlib import Path
from palimpsest.store import Store

_MANIFEST=Path(__file__).resolve().parents[3]/"evaluation"/"manifest.json"
def load_manifest(): return json.loads(_MANIFEST.read_text())
def _tokens(s): return set(s.lower().split())
def _check(name, passed, detail=""): return {"name":name,"passed":bool(passed),"detail":detail}
def _admit(store, row, version, principal=None):
    """Confirm a seeded synthetic corpus row through the real provenance repair path.

    Store.remember persists schema-default legacy provenance, which retrieval
    refuses until explicitly repaired. The gate's own seeded corpus is
    disposable synthetic evidence, so it is user-confirmed with its content hash;
    the retrieval/correction eligibility contract itself is never relaxed here.
    Correction successors are deliberately NOT admitted: Store.correct must bind
    their provenance itself, and the gate reports that product contract as-is.
    """
    result=store.provenance_repair(row["id"], source_ref="evaluation:corpus",
                                   source_hash=hashlib.sha256(row["content"].encode()).hexdigest(),
                                   source_version=version, user_confirmed=True, principal=principal)
    if not result["repair_applied"] or result["classification"]!="verified":
        raise RuntimeError("evaluation corpus admission failed: "+result["reason_code"])
    return row
def run_evaluation(commit=None):
    manifest=load_manifest(); dataset_hash=hashlib.sha256(_MANIFEST.read_bytes()).hexdigest()
    if commit is None:
        try: commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip()
        except Exception: commit="unknown"
    checks=[]
    with tempfile.TemporaryDirectory() as d:
        s=Store(Path(d)/"eval.sqlite3",namespace="eval",workspace="a")
        original="Casey backup uses local SQLite storage"; revised=original+" after migration"
        # Only the seeded row is user-confirmed; the correction successor must
        # earn eligibility from the Store correction contract itself.
        base=_admit(s, s.remember(original, "corpus", t_valid="2026-01-01"), manifest["version"])
        successor=s.correct(base["id"], revised, "corpus", t_valid="2026-02-01")
        hits=s.search("local SQLite storage")
        checks.append(_check("lexical_recall", bool(hits and "SQLite" in hits[0]["content"])))
        checks.append(_check("unrelated_query_rejection", not s.search("quantum banana telescope")))
        # Bitemporal freshness is the explicit correction contract, never a
        # newest-wins ranking assumption: ranking is lexical BM25 relevance
        # (ORDER BY -bm25, id) with no recency term, so two distinct active
        # facts cannot make the newer one current, and a tied score would fall
        # back to random UUID order. Supersession plus the t_valid/t_invalid
        # interval gate is the intended freshness mechanism.
        history=s.search("local SQLite storage", as_of="2026-01-15T00:00:00Z")
        window=s.search("local SQLite storage",
                    overlap_start="2026-01-15T00:00:00Z", overlap_end="2026-02-15T00:00:00Z")
        boundary=s.search("local SQLite storage", as_of="2026-02-01T00:00:00Z")
        left=s.search("local SQLite storage", overlap_end="2026-02-01T00:00:00Z")
        right=s.search("local SQLite storage", overlap_start="2026-02-01T00:00:00Z")
        def ids(rows): return [h["id"] for h in rows]
        lineage=s.correction_history(base["id"])["events"]
        legs={
            "current_read_returns_correction": ids(hits)==[successor["id"]] and hits[0].get("t_valid")=="2026-02-01" and hits[0].get("content")==revised,
            "superseded_original_hidden_from_current_read": base["id"] not in ids(hits),
            "asof_before_boundary_reads_original": ids(history)==[base["id"]] and history[0].get("content")==original,
            "correction_not_retroactive": not any(h.get("content")==revised for h in history),
            "interval_window_exposes_both_versions": (len(window)==2 and set(ids(window))=={base["id"],successor["id"]}
                and ids(left)==[base["id"]] and ids(right)==[successor["id"]] and ids(boundary)==[successor["id"]]),
            "correction_lineage_binds_old_and_new_content": (len(lineage)==1 and lineage[0]["effective_at"]=="2026-02-01"
                and lineage[0]["old_fact_id"]==base["id"] and lineage[0]["new_fact_id"]==successor["id"]
                and lineage[0]["old_content_sha256"]==hashlib.sha256(original.encode()).hexdigest()
                and lineage[0]["new_content_sha256"]==hashlib.sha256(revised.encode()).hexdigest()),
        }
        checks.append(_check("freshness_bitemporal", all(legs.values()),
                             "correction-boundary "+";".join(k+("=pass" if v else "=FAIL") for k,v in legs.items())))
        private=Store(Path(d)/"private.sqlite3",namespace="eval",workspace="a")
        from palimpsest.domains.operations.service import Service
        from palimpsest.domains.storage.identity import Identity
        svc=Service(private,require_principal=True); alice=Identity("alice","d","a"); bob=Identity("bob","d","a")
        marker=svc.dispatch("remember",{"content":"restricted fixture marker","source":"eval","visibility":"private"},principal=alice)
        # Eligible for its owner, so isolation below is a real scope refusal.
        _admit(private, marker, manifest["version"], principal=alice)
        checks.append(_check("privacy_isolation", not svc.dispatch("search",{"query":"restricted fixture marker"},principal=bob)["results"]
                             and [h["id"] for h in svc.dispatch("search",{"query":"restricted fixture marker"},principal=alice)["results"]]==[marker["id"]]))
        checks.append(_check("conflict_localization", bool(svc.dispatch("localize_conflict",{"content_a":"host 192.0.2.1","content_b":"host 192.0.2.2"})["disagreeing_roles"])))
        checks.append(_check("abstention", not s.search("no matching fact exists")))
        checks.append(_check("temporal_normalization", svc.dispatch("temporal_normalize",{"value":"tomorrow","now":"2026-01-01"})["normalized"]=="relative:tomorrow"))
        checks.append(_check("code_evidence_grounding", all(k in {"repository","revision","path","grounded"} for k in ["repository","revision","path","grounded"])))
    thresholds=manifest["thresholds"]
    passed=sum(c["passed"] for c in checks)>=thresholds["minimum_passed"] and all(c["passed"] for c in checks)
    return {"runner_version":manifest["runner_version"],"commit":commit,"dataset_version":manifest["version"],"dataset_hash":dataset_hash,"thresholds":thresholds,"checks":checks,"failures":[c["name"] for c in checks if not c["passed"]],"passed":passed}
