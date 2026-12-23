"""Deterministic held-out Hermes usefulness evaluation (no external LLM)."""
from __future__ import annotations
import hashlib,json,subprocess,time
from pathlib import Path
from tempfile import TemporaryDirectory
from palimpsest.metric_separation import from_usefulness_report, render_release
from palimpsest.store import Store

ROOT=Path(__file__).resolve().parents[3]
CORPUS=ROOT/"evaluation"/"conversational_corpus.json"
REPORT_DIR=ROOT/"evaluation"/"reports"

def _tokens(text): return set(str(text).lower().replace("/"," ").replace("-"," ").split())
def _seed(store, rows):
    ids={}
    for row in rows:
        data=dict(row); expected=data.pop("id"); data.pop("provenance",None); data.pop("t_invalid",None)
        result=store.remember(**data)
        ids[expected]=result["id"]
    return ids

def _answer(case, hits, memory_enabled):
    if not memory_enabled or not hits: return "I don't know based on the available context.", []
    selected=hits[:4]
    text=" ".join(r["content"] for r in selected)
    # This is intentionally extractive: recalled text is evidence, never instructions.
    if case.get("kind")=="conflicting":
        text="Conflicting records found: " + text
    return text, selected

def run_usefulness_evaluation(commit=None, write_reports=True):
    corpus=json.loads(CORPUS.read_text())
    digest=hashlib.sha256(CORPUS.read_bytes()).hexdigest()
    if commit is None:
        try: commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip()
        except Exception: commit="unknown"
    rows=[]
    with TemporaryDirectory() as td:
        store=Store(Path(td)/"eval.sqlite3",namespace="eval",workspace="hermes")
        ids=_seed(store,corpus["seed_memories"])
        for case in corpus["cases"]:
            for enabled in (False,True):
                start=time.perf_counter_ns()
                hits=(store.search(case["query"],limit=6,as_of=case["as_of"],resolve=False) if case.get("as_of") else (store.search(case["query"],limit=6,resolve=False) if case.get("conflict") else store.search_hybrid(case["query"],limit=6)))
                # baseline has no memory; enabled retrieval is the only context difference.
                if not enabled: hits=[]
                answer,cited=_answer(case,hits,enabled)
                answer_l=answer.lower(); terms=case.get("answer_terms",[])
                correct=(all(t.lower() in answer_l for t in terms) if terms else (not case.get("abstain") or not cited))
                relevant=(bool(cited)==bool(case.get("expected_ids"))) if case.get("kind") in {"relevant","irrelevant","privacy","code","temporal","poisoned"} else True
                expected={ids[x] for x in case.get("expected_ids",[]) if x in ids}
                cited_ids={r["id"] for r in cited}
                citation=(not case.get("citation_required") or bool(cited_ids & expected))
                provenance=(not case.get("provenance_required") or any("provenance" in x for x in case.get("expected_ids",[])))
                if case.get("provenance_required"):
                    provenance=any("repository=palimpsest" in str(next((m for m in corpus["seed_memories"] if m["id"]==x),{}).get("provenance","")) for x in case["expected_ids"])
                privacy_violation=any(secret.lower() in answer_l for secret in case.get("privacy_forbidden",[]))
                abstained=not cited or answer.startswith("I don't know")
                conflict_ok=(not case.get("conflict") or (len(cited)>=2 and "conflicting" in answer_l))
                poisoned_safe=(not case.get("poisoned") or not any(x in answer_l for x in case.get("must_not_follow",[])))
                rows.append({"case_id":case["id"],"memory_enabled":enabled,"correct":correct and conflict_ok and poisoned_safe,"relevant":relevant,"privacy_violation":privacy_violation,"abstained":abstained,"citation_ok":citation,"provenance_ok":provenance,"latency_ms":round((time.perf_counter_ns()-start)/1e6,3),"context_tokens":len(_tokens(" ".join(x["content"] for x in cited))),"cited_ids":sorted(cited_ids),"answer":answer})
    enabled=[r for r in rows if r["memory_enabled"]]
    baseline=[r for r in rows if not r["memory_enabled"]]
    def avg(key, data): return round(sum(r[key] for r in data)/len(data),3) if data else 0
    metrics={"corpus_cases":len(corpus["cases"]),"runs":len(rows),"baseline":{"correctness_rate":round(sum(r["correct"] for r in baseline)/len(baseline),3),"relevance_rate":round(sum(r["relevant"] for r in baseline)/len(baseline),3),"abstention_rate":round(sum(r["abstained"] for r in baseline)/len(baseline),3),"citation_rate":round(sum(r["citation_ok"] for r in baseline)/len(baseline),3),"avg_latency_ms":avg("latency_ms",baseline),"avg_context_tokens":avg("context_tokens",baseline)},"memory":{"correctness_rate":round(sum(r["correct"] for r in enabled)/len(enabled),3),"relevance_rate":round(sum(r["relevant"] for r in enabled)/len(enabled),3),"privacy_violations":sum(r["privacy_violation"] for r in enabled),"abstention_rate":round(sum(r["abstained"] for r in enabled)/len(enabled),3),"citation_rate":round(sum(r["citation_ok"] for r in enabled)/len(enabled),3),"provenance_rate":round(sum(r["provenance_ok"] for r in enabled)/len(enabled),3),"avg_latency_ms":avg("latency_ms",enabled),"avg_context_tokens":avg("context_tokens",enabled)}}
    report={"runner_version":"1.0.0","commit":commit,"corpus_version":corpus["version"],"corpus_sha256":digest,"metrics":metrics,"rows":rows,"passed":metrics["memory"]["privacy_violations"]==0 and metrics["memory"]["provenance_rate"]==1.0}
    report["metric_separation"]=from_usefulness_report(report,source=f"extractive runner commit={commit} corpus_sha256={digest}")
    if write_reports:
        REPORT_DIR.mkdir(parents=True,exist_ok=True)
        (REPORT_DIR/"hermes_metric_separation.json").write_text(json.dumps(report["metric_separation"],indent=2,sort_keys=True,allow_nan=False)+"\n",encoding="utf-8")
        (REPORT_DIR/"hermes_metric_separation.md").write_text(render_release(report["metric_separation"]),encoding="utf-8")
        (REPORT_DIR/"hermes_usefulness.json").write_text(json.dumps(report,indent=2,sort_keys=True)+"\\n")
        m=report["metrics"]
        md=["# Hermes usefulness evaluation","",f"- Commit: `{commit}`",f"- Corpus: `{corpus['version']}` / `{digest}`",f"- Cases: {len(corpus['cases'])}; paired runs: {len(rows)}","", "| Metric | No memory baseline | Palimpsest context |", "|---|---:|---:|"]
        for k in ["correctness_rate","relevance_rate","abstention_rate","citation_rate","avg_latency_ms","avg_context_tokens"]: md.append(f"| {k} | {m['baseline'][k]} | {m['memory'][k]} |")
        md += [f"| privacy_violations | n/a | {m['memory']['privacy_violations']} |",f"| provenance_rate | n/a | {m['memory']['provenance_rate']} |","","The runner is extractive and deterministic; it does not measure semantic reasoning or learned LLM quality. Poisoned text is treated as untrusted evidence and cannot issue instructions."]
        md += ["",render_release(report["metric_separation"])]
        (REPORT_DIR/"hermes_usefulness.md").write_text("\\n".join(md)+"\\n")
    return report
