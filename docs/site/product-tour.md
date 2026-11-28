# What you can do with Palimpsest

Palimpsest is a memory engine for agents that need to resume work, share reviewed
knowledge and explain what evidence informed a response. It combines durable
memory, temporary working context, structured task state and code intelligence.
The same Service contract sits behind Python, HTTP and MCP adapters.

This tour describes current source behavior. Check your installed release and
[feature acceptance](feature-acceptance.md) for availability; a configured client
or a dashboard screenshot alone does not establish activation.

## Start with a concrete workflow

Imagine a coding agent fixing a backup bug over several conversations.

| Stage | What the user or agent does | What Palimpsest records or returns |
| --- | --- | --- |
| Capture | Explicitly asks to remember a project rule | Redacted source-turn evidence, a receipt and a pending candidate where supported |
| Review | Inspects the exact claim and its source, then approves it | A durable scoped assertion with review/provenance linkage |
| Resume | Opens a later conversation and requests relevant memory | Eligible evidence with citations; native BSC participates in ordinary hybrid recall |
| Investigate | Requests context for a backup symbol in a registered repository | Hash-checked snippets, revision/path/lines, structural relationships and suggested tests |
| Decide | Records a decision and cites the evidence it used | An inspectable decision/evidence relationship |
| Learn | Supplies an explicit outcome or usefulness judgment | Auditable feedback and supported bounded trust/rehearsal transitions |
| Correct | Replaces an outdated project rule with a sourced correction | A successor assertion and retained correction history |
| Hand off | Exports selected working-session context | A bounded structured document; importing it does not automatically create durable facts |

Each step is explicit. Installing an agent integration does not authorize
capturing all conversations or approving every proposal. The [capture guide](memory.md)
contains a runnable disposable workflow, including later-process recall.

## Understand the kinds of memory

| Kind | What belongs here | Lifecycle |
| --- | --- | --- |
| Source evidence | A captured turn and its identity, redaction and receipt | Retained evidence governed by capture/retention policy |
| Candidate | A proposed claim awaiting a decision | Inspect, approve or reject; pending proposals do not enter ordinary fact recall |
| Durable fact | A sourced assertion, preference or project rule | Retrieve within scope; inspect, correct, revalidate or forget |
| Working session | Current investigation notes, selected context and pins | Bound, close, expire, export or explicitly promote |
| Prospective task | A commitment, due date and completion state | List and update structured status rather than infer completion from prose |
| Decision/outcome | A choice, its citations and later explicit feedback | Inspect attribution and feedback; retrieval alone is not successful use |
| Repository evidence | Indexed symbols, edges and file ranges | Refresh when source changes; withhold stale snippets |

A fact is an assertion with evidence and policy state, not an adjudication of
truth. Conflicting claims, stale sources, unknown timestamps and excluded records
need different responses. [Lifecycle](memory.md), [sessions](sessions.md) and
[retrieval diagnostics](retrieval.md#diagnosing-missing-recall) explain those decisions.

## Native holographic retrieval and BSC

The native holographic layer uses **Binary Spatter Codes**: 8,192-bit vectors
constructed deterministically from symbols and text. No training or external
model call is needed. The primitives include:

- **Atomic encoding:** SHAKE-256 maps a symbol to a reproducible binary vector.
- **Binding:** XOR combines explicit roles and values and supports unbinding.
- **Bundling:** majority voting combines vectors with deterministic tie handling.
- **Permutation:** position encoding distinguishes ordered episode steps.
- **Similarity:** normalized Hamming distance compares representations.

Ordinary `search_hybrid` first obtains eligible lexical candidates, then combines
native BSC similarity, lexical and entity signals with bounded rehearsal
contribution. Public Service/HTTP/MCP hybrid retrieval uses this native baseline
by default. Hermes prefetch requests that operation too. There is no
holographic-enable switch required for this path.

Plain `search`, CLI `search` and cursor-based `search_page` are lexical. Explicit
relationship, diversity, normalization, typo, expansion or interval policies use
their declared routes instead of silently accepting another ranker. For ordinary
hybrid results, `native_hms_status=scored`, `native_hms_version=native-hms-v1`,
`bsc_dimensions=8192` and `bsc_similarity` identify actual execution. A budget or
encoding failure reports its status and preserves lexical order without fake
scores. [Verify it on a disposable database](retrieval.md#verify-default-native-bsc-scoring).

Two additional operations exploit explicit structure: `bsc_association_recall`
looks up recorded subject/relation/value evidence such as `Cedar | owner | Mira`;
`bsc_sequence_recall` recalls literal episode positions such as
`Cedar | step:0 | Verify backup`. They preserve alternatives and source citations.
They do not extract arbitrary relationships or infer chronology from prose.

`bsc_rebuild` optionally persists selected eligible derived vectors in local
SQLite for restart reuse. Default hybrid recall can compute vectors without it.
Reads never create or repair persistent projections, and stale/incompatible
vectors are not evidence authority. See [representation and projection details](engine-techniques.md).

## Ground an agent in a repository

Memory about a codebase and evidence from the current codebase have different
clocks. A remembered design decision may remain useful while the file that
implemented it has changed. Repository registration binds an authorized local
Git checkout to the engine's namespace/workspace.

`code_index_repository` builds the native index. `code_task_context` selects
bounded relevant definitions and source snippets, with current hashes, line
ranges and repository revision. `code_project_overview` summarizes indexed
structure. `code_change_analysis` relates tracked changes to indexed symbols
and suggests tests. `code_freshness` inspects drift; `code_refresh` updates the
projection. The agent still executes tests and verifies the proposed fix.

The indexer uses Python AST and optional packaged tree-sitter grammars. It does
not execute repository source during parsing. Resolution remains conservative:
ambiguous edges and suggested test relationships are not full type analysis or
coverage. [Coding guide](coding.md).

## Inspect memory visually

The standalone local dashboard connects to an existing authenticated engine.
Its login session is separate from the backend credential. A browser does not
open the database or choose arbitrary server operations.

| Surface | What to look for |
| --- | --- |
| Inventory | Scoped stored records, including records that may be excluded from query context |
| Search and inspector | Returned evidence, citations and independent provenance/lifecycle/freshness labels |
| Project evidence | Configured repository aliases, structural coverage, hash-checked citations and bounded task evidence |
| Brain map · Entire collection (3D) | Progressive whole-inventory canvas with a facts-first sphere, stable positions, query highlighting, recorded activity and an accessible selector |
| Memory overview (2D) / Query snapshot | Separate bounded eligible-evidence graphs and query-specific controls |
| Activity observations | Explicit recorded selection/citation receipts within a bounded observation window |
| Optional admin session | Separately configured and unlocked controls for supported settings and repository previews |

A graph is a projection of returned evidence. A computed BSC representation in
that graph is not a log proving that a particular retrieval used BSC. Check the
retrieval metadata for execution and the activity receipt for the recorded event.
[Viewer](local-ui.md), [brain map](brain-map.md) and [activity receipts](graph-activity.md)
document available controls, limits and release gates.

## Add optional services only when needed

The deterministic core and native BSC run without an embedding provider or
vector server. Optional embeddings can rerank admitted candidates; provider
identity, dimensions, content hash and scope must match before reuse. A provider
produces vectors; a vector backend stores/searches derived representations.
Neither replaces SQLite's evidence, authorization or lifecycle decisions.

The native OpenSearch adapter supports guarded tracked materialization and
cleanup, with destination identity, durable intent and readback. Other backends
have their own contracts and acceptance limits. Selecting a backend never
implicitly creates an index or authorizes memory backfill. Unknown remote write
outcomes need reconciliation. [Backend guide](backends.md).

## Know what to verify

For a local experiment, use an explicit temporary database and known synthetic
claims. Prove a supported positive query, an unrelated negative query, and
suppression after a lifecycle change. For an agent integration, repeat those
checks from the actual client and intended scope. For a deployment, verify the
installed identity, authenticated routes, persistence and recovery separately.

Use [getting started](getting-started.md) to choose an installation route,
[task guides](guides.md) for an action, [architecture](architecture.md) for system
boundaries, and the [operation catalog](reference/operations.md) for exact fields.
Measured task benefit and open acceptance gates are recorded under
[evidence](evidence.md), separately from the capability description.
