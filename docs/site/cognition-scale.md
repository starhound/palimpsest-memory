# Cognition working-set scale: the 32-reference boundary

**Status: investigation only.** No runtime code, limit, defaults, or policy were changed. This page describes the current bounded design and a disposable native-store probe; it does not claim that larger working sets are implemented or qualified.

## Findings

A working set is an explicitly confirmed, exact pin of **1–32 distinct `(id, revision)` references**. The cap is enforced by the shared bind-ID validator (`palimpsest/cognition.py::_validate_bind_ids`), so the lifecycle engine cannot bind 33 references. The cognition selector independently accepts `max_ids` only in the range 1–32. Neither limit is an assertion that the source contains at most 32 memories: selection searches the source and returns a bounded ranked subset; the probe's uniquely matching 40th record was discoverable with a one-result query.

For `cognition_lifecycle.Engine.output`, the engine takes two consecutive exact snapshots of every pinned ID and revision and returns content only when both agree. Thus the observed one-snapshot source work grows with set membership (two passes over pins for each verification); it is not a constant-cost local cache hit. Recheck uses the same two-snapshot verification but returns no content. In this lifecycle API, a stable missing or changed pin invalidates the entire set, clears its references and schedule, and does not substitute a new revision. Read failure, scope mismatch, or disagreement between snapshots is not proof of invalidity and must not clear a set. This differs from [subset operations in a local sidecar](cognition-lifecycle.md), which may recompute with remaining eligible pins. These are deliberately conservative semantics, not a promise of a particular latency.

The native probe below created 40 records in a fresh temporary directory using the repository's own `Store`, with no private data or service. It exercised bind sizes 1, 32, and 33; selector discovery; repeated output/recheck; and correction-driven invalidation. On this checkout and interpreter, 30 repeated calls measured:

| Operation | Median | p95 (nearest-rank sample) |
| --- | ---: | ---: |
| output, 1 pin | 8.049 ms | 9.228 ms |
| output, 32 pins | 10.656 ms | 11.379 ms |
| recheck, 32 pins | 10.798 ms | 12.486 ms |

These are local native SQLite timings, not a remote-authority, Hermes-hook, encoder, or production latency benchmark. They include interpreter/runtime and source snapshot overhead; they are a small synthetic run with no confidence interval. Do not extrapolate them linearly to larger sets or different backends.

Observed functional results: 1 and 32 references bound successfully; 33 raised `ValueError: provide 1–32 distinct source IDs`; 32-pin output returned all 32; 32-pin recheck was `ok`; correcting one pinned record made recheck `invalidated` and status remain invalidated. On a 40-record corpus, a targeted `quartzneedle` query returned the unique record at corpus position 40, so retrieval is not limited to an assumed first 32 records. A broad query was also bounded to 32 results. This proves the selector can find a beyond-prefix match in this fixture, not general recall quality or unbiased ranking.

## Reproduce locally

Run from the checkout root with the project environment activated. The probe uses only the Python interpreter and a temporary directory; the temporary native DB, credentials, and working-set state are discarded on exit. It does not contact a service, download anything, or edit repository runtime files.

```bash
python3 -c '
import statistics, tempfile, time
from pathlib import Path
from palimpsest import cognition as c, cognition_lifecycle as lc
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    store = Store(root / "source.db", "scale-probe", "local")
    ids = []
    for i in range(40):
        marker = "quartzneedle" if i == 39 else "ordinary"
        row = store.remember(f"common searchable entry {i} {marker}", "user")
        store.provenance_repair(row["id"], source_ref="disposable-scale-probe")
        ids.append(row["id"])
    token = CredentialRegistry(store).provision("probe", "test", "local")["token"]
    source = c.Native(store, token)

    broad = source.select("common searchable entry", {"max_ids": 32, "max_bytes": 20000})
    targeted = source.select("quartzneedle", {"max_ids": 32, "max_bytes": 20000})
    assert len(broad["refs"]) == 32 and [r["id"] for r in targeted["refs"]] == [ids[39]]
    print("broad_count", len(broad["refs"]), "targeted_ids", len(targeted["refs"]),
          "target_at_40", ids[39] in [ref["id"] for ref in targeted["refs"]])

    state = lc.State(lc.open_private_db(root / "state"))
    engine = lc.Engine(source, lc.SQLiteWorkingSets(state), state)
    for count in (1, 32, 33):
        try:
            result = engine.bind(f"set-{count}", ids[:count], confirm=True,
                                 request_id=f"bind-{count}")
            print("bind", count, result["status"], len(result["refs"]))
            assert count != 33 and len(result["refs"]) == count
        except ValueError as exc:
            assert count == 33 and "1–32 distinct source IDs" in str(exc)
            print("bind", count, type(exc).__name__, str(exc))

    for count in (1, 32):
        name = f"set-{count}"
        samples = []
        for _ in range(30):
            start = time.perf_counter()
            result = engine.output(name)
            samples.append((time.perf_counter() - start) * 1000)
            assert result["status"] == "ok" and len(result["items"]) == count
        ordered = sorted(samples)
        print("output", count, "median_ms", round(statistics.median(ordered), 3),
              "p95_ms", round(ordered[28], 3))

    samples = []
    for _ in range(30):
        start = time.perf_counter()
        result = engine.recheck("set-32")
        samples.append((time.perf_counter() - start) * 1000)
        assert result["status"] == "ok"
    ordered = sorted(samples)
    print("recheck32", "median_ms", round(statistics.median(ordered), 3),
          "p95_ms", round(ordered[28], 3))

    store.correct(ids[0], "changed record content, unique revision", "user")
    print("after_correct", engine.recheck("set-32")["status"],
          "stored_status", engine.status("set-32")["status"])
    state.close()
'
```

For the run recorded above, the command reported `broad_count 32`, `targeted_ids 1`, `target_at_40 True`; successful binds at 1 and 32; rejection at 33; and invalidation after correction. Timing output is environment-dependent. The p95 above uses the 29th sorted sample (nearest-rank 95th percentile for 30 observations).

## Constraints and recommendation

Keep the 32 cap in place unless a separately reviewed change replaces **all** relevant contracts and passes backend-specific qualification. One bounded pin list makes exact revision checks, atomic invalidation, lifecycle scheduling, materialization provenance, response sizing, and operator review tractable. Raising only the validator would leave selector budgets, caller envelopes, and maintenance/read paths inconsistent. More pins increase per-read source work and create larger failure domains: one stale member invalidates the whole set, and two snapshots must agree across the full selection.

For current workloads, use multiple explicitly named, disjoint sets when separation is meaningful, and query the source selector afresh for a targeted bounded selection when it is not. A collection of sets is not a transparent substitute for one larger set: cross-set aggregation, ordering, duplicate handling, and coherent snapshot semantics are not supplied by this probe. Do not claim a multi-set result is atomic.

## Future design directions — not implemented

Any future dynamic sets, hierarchical retrieval, or consolidation orchestration must be designed as a new opt-in capability, not inferred from this experiment:

- **Dynamic sets:** keep source scope and authorization explicit; resolve candidate IDs to exact current revisions; bind a deterministic generation and membership digest; use bounded paging and response budgets; make updates conditional and auditable. Never silently mutate an operator-confirmed set, widen a profile's scope, or refresh a stale pin in place. Revalidate authorization and exact revisions immediately before disclosure. On partial reads or uncertainty, withhold output and preserve pins for retry.
- **Hierarchical retrieval:** treat parent summaries, clusters, and indexes as derived candidate-discovery aids, not evidence. Carry source IDs and expected revisions through every level; validate every descendant before returning derived text. A stale/deleted/revoked descendant must invalidate or withhold the whole dependent summary, not merely remove its citation. Measure discovery misses separately from evidence-admission misses, and require a next-authorized-result control so filtering after top-k cannot leak rank or leave a revealing vacancy.
- **Consolidation orchestration:** distinguish candidate generation from a durable decision and source mutation. Keep similarity as a proposal signal only; require provenance, ownership/consent, explicit review policy, idempotent request IDs, conditional expected revisions, and durable receipts. Reserve/commit ordering must prevent a retry from duplicating a mutation; uncertain outcomes must fail closed and reconcile through authorized receipts. Protected-review records and cross-scope candidates must remain excluded unless a separately authenticated review contract permits them.
- **Safety and qualification:** bound fan-out, bytes, descendants, retries, and wall-clock time; use fair resumable work with durable cursors; reconcile after missed notifications; and test revoke/forget/correct/expiry both before selection and between selection and response assembly. Preserve no-content diagnostics for unauthorized records. Benchmark native and remote backends independently under matched read, candidate, output, and validation budgets, with correctness gates before any latency claim.

No dynamic-set coordinator, hierarchy, multi-set merger, consolidation workflow, or cap increase was implemented by this investigation.