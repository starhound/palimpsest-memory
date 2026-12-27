# Techniques and algorithms

Reference the implemented retrieval, projection, and evidence-checking paths here; use the runnable [Holographic Memory and Binary Spatter Codes](holographic-memory.md) guide for an introduction. Ranking scores never create authority, and implementation detail is not evidence of task-performance benefit.

<div class="pm-jumps" markdown>

- [Identify the active retrieval path](#1-know-which-path-you-are-reading)
- [Persistent BSC projection](bsc-projection.md#explicit-persistent-bsc-projection)
- [BSC / HDC / VSA concepts](bsc-model.md#2-understand-native-bsc-hdc-vsa)
- [Separate implementation from demonstrated benefit](#4-separate-implementation-from-demonstrated-benefit)
- [Recovery and retained state](bsc-recovery.md#compare-an-old-backup-against-current-retained-memory-state)

</div>

Palimpsest is a **transactional evidence store with bounded retrieval**, not an
LLM trained to remember. Its local SQLite records own identity, scope, revisions,
provenance, conflicts, consent, retention and audit state.

## Know which path you are reading { #1-know-which-path-you-are-reading }

| Entry point | Candidate source and ranker |
| --- | --- |
| `Store.search()` | Scoped FTS5/lexical and clause-support checks with bounded typed-entity evidence; no BSC scoring |
| Direct `Store.search_hybrid()` without policy overrides | Eligible `Store.search()` candidates, then native BSC text similarity + lexical + entity scores and bounded rehearsal signal |
| SQLite `Service.dispatch('search_hybrid', …)` in the usual configuration | `ResearchLayer.configured_hybrid_search()`; native BSC/lexical/entity fusion without an embedding provider/index. With both configured, a positive vector signal selects cosine ordering, with BSC breaking equal cosine scores. Failure or no positive vector signal preserves lexical order. |
| Policy-bearing public hybrid requests | Route to explicit policy implementations through `Store.search_hybrid()`/`Store.search()`; do not silently combine arbitrary policy, interval and vector paths |
| [OpenSearch authority](opensearch-memory-authority.md) `memory_search_hybrid` | Its own bounded lexical/vector/entity union and current-document checks, then BSC contributes directly to the fused ranking. Not the SQLite optional-vector route. |
| `context_packet` | Bounded serialization of eligible evidence and explicit retrieval attribution; not an independent memory authority |

Ordinary public SQLite hybrid requests use the same bounded native BSC scorer
as direct Store hybrid retrieval. `native_hms_version: native-hms-v1` and per-row
`native_hms_status: scored` attest actual scoring, with raw `bsc_similarity`
and `bsc_dimensions`. Health describes the executable contract, not whether a
particular request ran. `retrieval_method` retains the existing optional-vector
compatibility labels; `deterministic-fallback` does not mean BSC was bypassed.
Explicit policy/interval paths still do **not** silently opt into BSC ranking.

SQLite native scoring is all-or-nothing within 200 candidates, 4,096 characters per
query/document and 32,768 total characters. It never truncates evidence to fit:
`budget-exceeded` or `unavailable` preserves lexical order with no invented score.
Query and duplicate document vectors are computed once per call unless an
operator explicitly rebuilt a matching persistent projection. Ordinary reads
never populate or repair a projection. No automatic ingestion is introduced.

## Choose a guide

- **[BSC and other ranking signals](bsc-model.md)** — Compare binary similarity, lexical support and learned vectors.
- **[Persistent BSC and literal recall](bsc-projection.md)** — Build a projection, then look up a named association or an explicit sequence.
- **[Python client examples](bsc-client.md)** — Compare hybrid evidence with literal reads using the Python client.
- **[Read budgets and MCP queues](bsc-admission.md)** — Distinguish overload and admission deadlines from a genuine empty answer.
- **[Execution and result limits](bsc-execution.md)** — Interpret partial results, explicit gaps and request-local caches.
- **[Experimental projection contracts](bsc-experimental.md)** — Check vector identity, source snapshots, rebuild and replay requirements before testing writes.
- **[Projection recovery and replay](bsc-recovery.md)** — Trace invalidation, purge and recovery without silently changing the selected records.

[Open section: Understand native BSC / HDC / VSA →](bsc-model.md#2-understand-native-bsc-hdc-vsa){ .pm-bookmark #2-understand-native-bsc-hdc-vsa }
[Open section: Put the other mechanisms in context →](bsc-model.md#3-put-the-other-mechanisms-in-context){ .pm-bookmark #3-put-the-other-mechanisms-in-context }
[Open section: Explicit persistent BSC projection →](bsc-projection.md#explicit-persistent-bsc-projection){ .pm-bookmark #explicit-persistent-bsc-projection }
[Open section: Explicit role-bound association recall →](bsc-projection.md#explicit-role-bound-association-recall){ .pm-bookmark #explicit-role-bound-association-recall }
[Open section: Explicit persistent episode steps →](bsc-projection.md#explicit-persistent-episode-steps){ .pm-bookmark #explicit-persistent-episode-steps }
[Open section: Python-client full hybrid evidence →](bsc-client.md#python-client-full-hybrid-evidence){ .pm-bookmark #python-client-full-hybrid-evidence }
[Open section: Python-client literal recall →](bsc-client.md#python-client-literal-recall){ .pm-bookmark #python-client-literal-recall }
[Open section: Python-client acceptance boundary →](bsc-client.md#python-client-acceptance-boundary){ .pm-bookmark #python-client-acceptance-boundary }
[Open section: Native BSC read admission and recovery →](bsc-admission.md#native-bsc-read-admission-and-recovery){ .pm-bookmark #native-bsc-read-admission-and-recovery }
[Open section: Bounded literal-association ambiguity →](bsc-admission.md#bounded-literal-association-ambiguity){ .pm-bookmark #bounded-literal-association-ambiguity }
[Open section: Episode agreement after explicit correction →](bsc-admission.md#episode-agreement-after-explicit-correction){ .pm-bookmark #episode-agreement-after-explicit-correction }
[Open section: Lossless native tool-result JSON →](bsc-admission.md#lossless-native-tool-result-json){ .pm-bookmark #lossless-native-tool-result-json }
[Open section: Native MCP read overload is not empty recall →](bsc-admission.md#native-mcp-read-overload-is-not-empty-recall){ .pm-bookmark #native-mcp-read-overload-is-not-empty-recall }
[Open section: Opt-in bounded FIFO MCP read waiting →](bsc-admission.md#opt-in-bounded-fifo-mcp-read-waiting){ .pm-bookmark #opt-in-bounded-fifo-mcp-read-waiting }
[Open section: Opt-in bounded FIFO MCP write waiting →](bsc-admission.md#opt-in-bounded-fifo-mcp-write-waiting){ .pm-bookmark #opt-in-bounded-fifo-mcp-write-waiting }
[Open section: Terminal MCP queue admission fence (embedding hosts) →](bsc-admission.md#terminal-mcp-queue-admission-fence-embedding-hosts){ .pm-bookmark #terminal-mcp-queue-admission-fence-embedding-hosts }
[Open section: Bounded BSC result counts and display omissions →](bsc-execution.md#bounded-bsc-result-counts-and-display-omissions){ .pm-bookmark #bounded-bsc-result-counts-and-display-omissions }
[Open section: Observed episode interior gaps →](bsc-execution.md#observed-episode-interior-gaps){ .pm-bookmark #observed-episode-interior-gaps }
[Open section: Bounded reads of malformed BSC projections →](bsc-execution.md#bounded-reads-of-malformed-bsc-projections){ .pm-bookmark #bounded-reads-of-malformed-bsc-projections }
[Open section: Resume from an explicit episode position →](bsc-execution.md#resume-from-an-explicit-episode-position){ .pm-bookmark #resume-from-an-explicit-episode-position }
[Open section: Selected episode projection work →](bsc-execution.md#selected-episode-projection-work){ .pm-bookmark #selected-episode-projection-work }
[Open section: Selected association projection work →](bsc-execution.md#selected-association-projection-work){ .pm-bookmark #selected-association-projection-work }
[Open section: Final BSC rebuild expiry admission →](bsc-execution.md#final-bsc-rebuild-expiry-admission){ .pm-bookmark #final-bsc-rebuild-expiry-admission }
[Open section: Request-local BSC association value reuse →](bsc-execution.md#request-local-bsc-association-value-reuse){ .pm-bookmark #request-local-bsc-association-value-reuse }
[Open section: Request-local episode fallback encoding reuse →](bsc-execution.md#request-local-episode-fallback-encoding-reuse){ .pm-bookmark #request-local-episode-fallback-encoding-reuse }
[Open section: Algebraic consistency of cached BSC bindings →](bsc-execution.md#algebraic-consistency-of-cached-bsc-bindings){ .pm-bookmark #algebraic-consistency-of-cached-bsc-bindings }
[Open section: Empty literal association admission avoids encoding →](bsc-execution.md#empty-literal-association-admission-avoids-encoding){ .pm-bookmark #empty-literal-association-admission-avoids-encoding }
[Open section: Final BSC rebuild admission cannot invalidate certified writes →](bsc-execution.md#final-bsc-rebuild-admission-cannot-invalidate-certified-writes){ .pm-bookmark #final-bsc-rebuild-admission-cannot-invalidate-certified-writes }
[Open section: Experimental projection queries require exact vector identity →](bsc-experimental.md#experimental-projection-queries-require-exact-vector-identity){ .pm-bookmark #experimental-projection-queries-require-exact-vector-identity }
[Open section: Experimental linked projections honor source read admission →](bsc-experimental.md#experimental-linked-projections-honor-source-read-admission){ .pm-bookmark #experimental-linked-projections-honor-source-read-admission }
[Open section: Experimental BSC MCP result envelopes →](bsc-experimental.md#experimental-bsc-mcp-result-envelopes){ .pm-bookmark #experimental-bsc-mcp-result-envelopes }
[Open section: Experimental linked projection source snapshots →](bsc-experimental.md#experimental-linked-projection-source-snapshots){ .pm-bookmark #experimental-linked-projection-source-snapshots }
[Open section: Experimental rebuild retries retain the original result →](bsc-experimental.md#experimental-rebuild-retries-retain-the-original-result){ .pm-bookmark #experimental-rebuild-retries-retain-the-original-result }
[Open section: Experimental rebuild is document-kind safe and transactional →](bsc-experimental.md#experimental-rebuild-is-document-kind-safe-and-transactional){ .pm-bookmark #experimental-rebuild-is-document-kind-safe-and-transactional }
[Open section: Experimental purge retires owned source snapshots atomically →](bsc-experimental.md#experimental-purge-retires-owned-source-snapshots-atomically){ .pm-bookmark #experimental-purge-retires-owned-source-snapshots-atomically }
[Open section: Experimental association writes share one replay ledger →](bsc-experimental.md#experimental-association-writes-share-one-replay-ledger){ .pm-bookmark #experimental-association-writes-share-one-replay-ledger }
[Open section: Experimental sequence writes preserve ordered replay identity →](bsc-experimental.md#experimental-sequence-writes-preserve-ordered-replay-identity){ .pm-bookmark #experimental-sequence-writes-preserve-ordered-replay-identity }
[Open section: Experimental invalidation retries preserve the original selection outcome →](bsc-recovery.md#experimental-invalidation-retries-preserve-the-original-selection-outcome){ .pm-bookmark #experimental-invalidation-retries-preserve-the-original-selection-outcome }
[Open section: Experimental purge retries never select newly eligible rows →](bsc-recovery.md#experimental-purge-retries-never-select-newly-eligible-rows){ .pm-bookmark #experimental-purge-retries-never-select-newly-eligible-rows }
[Open section: Experimental recovery retries preserve the original status-change receipt →](bsc-recovery.md#experimental-recovery-retries-preserve-the-original-status-change-receipt){ .pm-bookmark #experimental-recovery-retries-preserve-the-original-status-change-receipt }
[Open section: Inspect historical experimental BSC source bindings without cleanup →](bsc-recovery.md#inspect-historical-experimental-bsc-source-bindings-without-cleanup){ .pm-bookmark #inspect-historical-experimental-bsc-source-bindings-without-cleanup }
[Open section: Explicitly reconcile a bounded selection of historical orphan bindings →](bsc-recovery.md#explicitly-reconcile-a-bounded-selection-of-historical-orphan-bindings){ .pm-bookmark #explicitly-reconcile-a-bounded-selection-of-historical-orphan-bindings }
[Open section: Canonical recovery commits complete BSC payload state →](bsc-recovery.md#canonical-recovery-commits-complete-bsc-payload-state){ .pm-bookmark #canonical-recovery-commits-complete-bsc-payload-state }
[Open section: Compare an old backup against current retained memory state →](bsc-recovery.md#compare-an-old-backup-against-current-retained-memory-state){ .pm-bookmark #compare-an-old-backup-against-current-retained-memory-state }

## Separate implementation from demonstrated benefit { #4-separate-implementation-from-demonstrated-benefit }

Tests establish algebraic/contract behavior and selected integration paths.
They do not show that BSC is better than lexical retrieval, that the engine
outperforms good handoff summaries, or that all external vendor services have
passed live acceptance. Preserve failed-first studies and distinguish a focused
pass, canonical suite, actual deployment, and representative workflow outcome.

Source anchors: `palimpsest/holographic.py`, `store.py::search/search_hybrid`,
`service.py::_dispatch`, `research.py::configured_hybrid_search/hybrid_search`,
`tests/test_holographic.py`, `test_holographic2.py`, `test_hybrid_memory.py` and
`test_typed_abstention.py`. See [retrieval](retrieval.md),
[architecture](architecture.md) and [evaluation](evaluation.md).

<div class="pm-next" markdown>
[← Follow a query](retrieval.md) [What has been measured →](evidence.md) [Backend configuration](backends.md)
</div>